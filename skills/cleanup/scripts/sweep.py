#!/usr/bin/env python3
"""cleanup 台账到期清扫：读台账，到期条目移入废纸篓/回收站，删掉已处理行。

只依赖标准库。无交互、幂等，可由 cleanup 技能、Alma hooks、launchd 重复调用。
台账列为：路径｜项目｜档位｜交付时间｜到期时间｜来源线程｜说明（按表头名取列，缺表头时按此顺序）。
--alma-hook 从 stdin 读取 Alma chat.message.didReceive 事件，在内存中核对本轮证据后补登记
本轮新建的 .tmp/ 普通文件和过程计划（72 小时）；事件里的消息、命令和回复内容不落盘。

任务级静默清理（与旧台账共存）：
  sweep.py --ledger P --trash-log P --json --task ID --action ACTION [--root ABS]
           [--source THREAD] [--short PATH ...] [--work PATH ...] [--team PATH ...] [--protect PATH ...]
  ACTION：begin（首次开始/返工，立刻冻结旧清理直到交付）、deliver（交付后统一重置该任务
  仍有效候选的静默起点：short 24h / work 72h / team 168h；无新变更的重复 deliver 不续期）、
  hold（无限暂停，begin/deliver 不清除）、resume（恢复计时）、accept（验收已交付版本，可提前
  清理；返工未交付时拒绝）、protect（只加保护，不改期限、不交付、不算验收）、status（只读）。
  进程内入口：sweep.run_task(ledger, trash_log, task, action, root, ...)；不带 --action 的
  原 sweep 照常在锁内处理到期项（含任务候选），新任务命令只动本任务。
  任务状态存在 <台账>.tasks.json，候选路径另写入台账注释块，旧脚本只当普通文本、不会误删；
  状态文件缺失或损坏时一律保守处理：不登记、不删文件。
"""

import argparse
import copy
import datetime as dt
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import urllib.parse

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

AUTO_MARKER = "cleanup-auto:v1"
AUTO_TIER = "自动清理"
AUTO_TIERS = (AUTO_TIER, "自动", "自动登记")
AUTO_TTL = dt.timedelta(days=3)
BIRTH_TIME_TOLERANCE_S = 0.01  # 仅结束端毫秒级误差；开始端不提前
DEPENDENCY_DIRS = frozenset({
    "node_modules", "vendor", "venv", "env", "site-packages", "dist", "build",
    "bower_components", "target", ".git", ".hg", ".svn", ".venv", "__pycache__",
})
LEDGER_HEADER = ("| 路径 | 项目 | 档位 | 交付时间 | 到期时间 | 来源线程 | 说明 |\n"
                 "|------|------|------|----------|----------|----------|------|\n")
AUTO_PAIR_RE = re.compile(r"(root|dev|ino|mtime_ns|size|birth_ns)=([^\s|;]+)")
WORKSPACE_FIELDS = ("workspace", "workspacePath", "workspace_path", "workspaceRoot", "workspace_root", "cwd")
MENTION_EXCLUDE = r"\s`\"'，。；、：:,;（）()\[\]<>|*?"
THREAD_ID_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")
DELETE_RE = re.compile(r"(?<!不要)(?<!勿)(?<!别)(?<!不)(?:删除|清理|移除|删掉|清掉)")

# --- 任务级静默清理（旧台账/旧自动项共存）-----------------------------------
TASK_ACTIONS = ("begin", "deliver", "hold", "resume", "accept", "protect", "status")
TASK_TTL = {
    "short": dt.timedelta(hours=24),
    "work": dt.timedelta(hours=72),
    "team": dt.timedelta(hours=168),
}
TASK_CATEGORIES = ("short", "work", "team")
TASK_STATE_VERSION = 1
TASK_ID_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,64}$")
TASK_BLOCK_BEGIN = "<!-- cleanup-task:v1:begin -->"
TASK_BLOCK_END = "<!-- cleanup-task:v1:end -->"
TASK_BLOCK_PREFIX = "<!-- cleanup-task:v1 "
TASK_LINE_RE = re.compile(r"^\s*cleanup-task\s*[:：]\s*(\S+)(?:\s+(\S.*?))?\s*$", re.IGNORECASE)
TASK_TS_FMT = "%Y-%m-%d %H:%M:%S"
DIGEST_LIMIT = 8 * 1024 * 1024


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


# ---------------------------------------------------------------------------
# Alma hook：本轮自动登记辅助
# ---------------------------------------------------------------------------


def _birthtime_s(st):
    value = getattr(st, "st_birthtime", None)
    if value is None or value <= 0:
        return None
    return float(value)


def _birthtime_ns(st):
    value = getattr(st, "st_birthtime_ns", None)
    if isinstance(value, int) and value > 0:
        return value
    value = _birthtime_s(st)
    if value is None:
        return None
    return int(round(value * 1_000_000_000))


def _part_type(part):
    value = part.get("type") if isinstance(part, dict) else None
    return value if isinstance(value, str) else ""


def _op_window(part):
    started = part.get("executionStartedAt")
    duration = part.get("executionDurationMs", 0)
    if isinstance(started, bool) or not isinstance(started, (int, float)):
        return None
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        return None
    started = float(started)
    duration = float(duration)
    if not math.isfinite(started) or not math.isfinite(duration):
        return None
    if started < 0 or duration < 0:
        return None
    return started / 1000.0, (started + duration) / 1000.0


def _valid_root(root):
    if not isinstance(root, str):
        return None
    root = root.strip()
    if not root or not os.path.isabs(root):
        return None
    if "\x00" in root or "\n" in root or "\r" in root or "|" in root:
        return None
    root = os.path.normpath(root)
    if root in PROTECTED_PATHS:
        return None
    home = os.path.normpath(os.path.expanduser("~"))
    if root == home or home.startswith(root + os.sep):
        return None
    try:
        st = os.lstat(root)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return None
    return root


def _resolve_raw_under_root(raw, root, allow_trailing_slash=False):
    if not isinstance(raw, str):
        return None, "malformed"
    raw = raw.strip()
    if not raw:
        return None, "malformed"
    if "\x00" in raw or "\n" in raw or "\r" in raw or "|" in raw:
        return None, "malformed"
    if raw.startswith("~"):
        return None, "malformed"
    if any(ord(ch) < 32 for ch in raw):
        return None, "malformed"
    if any(ch in raw for ch in "*?[]{}"):
        return None, "glob"
    if raw.endswith("/") and not allow_trailing_slash:
        return None, "directory"
    raw_parts = raw.split("/")
    if ".." in raw_parts:
        return None, "dotdot"
    root_n = os.path.normpath(root)
    if os.path.isabs(raw):
        path = os.path.normpath(raw)
    else:
        path = os.path.normpath(os.path.join(root_n, raw))
    if not os.path.isabs(path):
        return None, "relative"
    try:
        if os.path.commonpath([root_n, path]) != root_n:
            return None, "outside"
    except ValueError:
        return None, "outside"
    if path == root_n:
        return None, "root"
    return path, ""


def _relative_category(root, path):
    root_n = os.path.normpath(root)
    path_n = os.path.normpath(path)
    try:
        if os.path.commonpath([root_n, path_n]) != root_n:
            return None
    except ValueError:
        return None
    if path_n == root_n:
        return None
    rel = os.path.relpath(path_n, root_n)
    parts = rel.split(os.sep)
    if parts and parts[0] == ".tmp" and len(parts) >= 2:
        return "tmp"
    if parts and parts[-1].lower() == "plan.md":
        dirs = parts[:-1]
        if any(part.startswith(".") or part in DEPENDENCY_DIRS for part in dirs):
            return None
        return "plan"
    return None


def _walk_inside_root(root_n, path_n):
    """核对路径：在根内、无符号链接链、普通文件、非硬链、不越界。返回 (lstat, reason)。"""
    if "\x00" in path_n or "\n" in path_n or "\r" in path_n or "|" in path_n:
        return None, "malformed"
    if os.path.islink(root_n):
        return None, "root-symlink"
    try:
        if os.path.commonpath([root_n, path_n]) != root_n or path_n == root_n:
            return None, "outside"
    except ValueError:
        return None, "outside"
    try:
        rel = os.path.relpath(path_n, root_n)
    except ValueError:
        return None, "outside"
    if rel == ".." or rel.startswith(".." + os.sep) or os.path.isabs(rel):
        return None, "outside"
    cur = root_n
    parts = rel.split(os.sep)
    final_st = None
    for index, part in enumerate(parts):
        if part in ("", "."):
            return None, "malformed"
        if part == "..":
            return None, "dotdot"
        cur = os.path.join(cur, part)
        try:
            st = os.lstat(cur)
        except OSError:
            return None, "missing"
        if stat.S_ISLNK(st.st_mode):
            return None, "symlink"
        if index < len(parts) - 1:
            if not stat.S_ISDIR(st.st_mode):
                return None, "not-directory"
        else:
            if not stat.S_ISREG(st.st_mode):
                return None, "not-regular"
            if st.st_nlink != 1:
                return None, "hardlink"
            final_st = st
    if final_st is None:
        return None, "missing"
    try:
        real_root = os.path.realpath(root_n)
        real_path = os.path.realpath(path_n)
        if os.path.commonpath([real_root, real_path]) != real_root or real_path == real_root:
            return None, "outside-realroot"
    except (OSError, ValueError):
        return None, "outside"
    return final_st, ""


def _check_auto_path(root, path):
    """核对自动登记路径：在根内、无符号链接链、普通文件、非硬链。返回 (lstat, reason)。"""
    if not root or not isinstance(root, str) or not os.path.isabs(root):
        return None, "relative"
    if not isinstance(path, str) or not os.path.isabs(path):
        return None, "relative"
    if "\x00" in path or "\n" in path or "\r" in path or "|" in path:
        return None, "malformed"
    root_n = os.path.normpath(root)
    path_n = os.path.normpath(path)
    if os.path.islink(root_n):
        return None, "root-symlink"
    category = _relative_category(root_n, path_n)
    if category is None:
        return None, "outside"
    return _walk_inside_root(root_n, path_n)


def _birth_in_window(st, windows):
    birth = _birthtime_s(st)
    if birth is None:
        return False
    for start, end in windows:
        if start <= birth <= end + BIRTH_TIME_TOLERANCE_S:
            return True
    return False


def _is_success_bash(part):
    if _part_type(part) not in ("tool-Bash", "Bash"):
        return False
    if part.get("state") != "output-available":
        return False
    out = part.get("output")
    if not isinstance(out, dict):
        return False
    if out.get("exitCode") != 0:
        return False
    if out.get("timedOut") or out.get("background"):
        return False
    return True


def _write_success(out):
    """Write 输出必须明确表明成功并给出写入路径；返回 (ok, file_path)。"""
    if not isinstance(out, dict) or not out:
        return False, None
    if out.get("error") or out.get("isError") is True or out.get("failed") is True:
        return False, None
    if out.get("timedOut") is True or out.get("background") is True:
        return False, None
    for key in ("success", "ok"):
        if key in out and out[key] is not True:
            return False, None
    path = out.get("file_path")
    if not isinstance(path, str) or not path.strip():
        return False, None
    if out.get("success") is True or out.get("ok") is True:
        return True, path
    written = out.get("bytes_written")
    if isinstance(written, int) and not isinstance(written, bool) and written >= 0:
        return True, path
    return False, None


def _shell_tokens(command):
    """返回 token 列表；引号等解析失败返回 None（不猜）。"""
    if not isinstance(command, str):
        return None
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        return list(lexer)
    except (ValueError, TypeError):
        return None


def _clean_target(token):
    if not isinstance(token, str):
        return None
    if token != token.strip():
        return None
    if not token or token in (".", ".."):
        return None
    if any(ch in token for ch in "*?[]{}") or "$" in token or "`" in token:
        return None
    return token


def _command_write_targets(command):
    """只提取明确的写目标：重定向目标或常见写入命令的目标，不把 cat/ls 的读取路径当创建证据。"""
    if not isinstance(command, str):
        return []
    tokens = _shell_tokens(command)
    # 多行命令、子命令中的目录切换也会改变相对路径的含义。
    if tokens is None or any(t in ("cd", "pushd", "popd") for t in tokens):
        return []
    operators = {";", "&&", "||", "|", "&", "(", ")", "\n"}
    segments = []
    current = []
    redirects = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in operators:
            if current or redirects:
                segments.append((current, redirects))
            current, redirects = [], []
            index += 1
            continue
        if token.startswith("#"):
            # 注释中的分号不是命令分隔符。后续内容不再作为写入证据。
            break
        is_redirect = bool(re.match(r"^[0-9]*&?(?:>>?|>\|)$", token))
        if is_redirect:
            if index + 1 < len(tokens):
                nxt = tokens[index + 1]
                if not nxt.startswith("&"):
                    redirects.append(nxt)
                index += 2
            else:
                index += 1
            continue
        inline = re.match(r"^[0-9]*&?>>?\|?(\S+)$", token)
        if inline and token not in operators:
            target = inline.group(1)
            if not target.startswith("&"):
                redirects.append(target)
            index += 1
            continue
        current.append(token)
        index += 1
    if current or redirects:
        segments.append((current, redirects))

    targets = []
    for args, redir_targets in segments:
        while args and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", args[0]):
            args = args[1:]
        targets.extend(redir_targets)
        if not args:
            continue
        name = os.path.basename(args[0])
        rest = args[1:]
        non_opts = [arg for arg in rest if not arg.startswith("-")]
        if name in ("touch", "tee"):
            targets.extend(non_opts)
        elif name in ("cp", "mv", "install", "ln"):
            if len(non_opts) >= 2:
                targets.append(non_opts[-1])
        elif name == "dd":
            for arg in rest:
                if arg.startswith("of="):
                    targets.append(arg[3:])
        elif name in ("curl", "wget"):
            for pos, arg in enumerate(rest):
                if arg in ("-o", "-O", "--output") and pos + 1 < len(rest):
                    targets.append(rest[pos + 1])
                elif arg.startswith("--output="):
                    targets.append(arg.split("=", 1)[1])
    cleaned = []
    for raw in targets:
        target = _clean_target(raw)
        if target and target not in cleaned:
            cleaned.append(target)
    return cleaned


def _safe_thread_id(event):
    if not isinstance(event, dict):
        return "-"
    input_obj = event.get("input")
    raw = input_obj.get("threadId") if isinstance(input_obj, dict) else None
    if not isinstance(raw, str):
        return "-"
    raw = raw.strip()
    if not raw or not THREAD_ID_RE.match(raw):
        return "-"
    return raw


def _response_text(input_obj):
    if not isinstance(input_obj, dict):
        return ""
    response = input_obj.get("response")
    if not isinstance(response, dict):
        return ""
    content = response.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = []
        for item in content:
            if isinstance(item, str):
                texts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                texts.append(item["text"])
        return "\n".join(texts)
    return ""


_SIGNAL_RE = re.compile(
    r"(?:保留\s*[:：]|交付物|交付文件|交付成果|最终交付|最终产品|成果|"
    r"(?<![不无未非勿别])保留|请保留|勿删|不要删|别删|不要清理|勿清理)"
)
_NEG_KEEP_RE = re.compile(r"(?:不|不要|无需|不必|不用|不再|没有)\s*保留")


def _extract_mentions(text, root):
    if not isinstance(text, str) or not root:
        return []
    root_n = os.path.normpath(root)
    # 路径/目录匹配：反引号或引号内的可含空格；裸文本按路径片段匹配，支持中文
    quoted = re.finditer(r"`([^`]+)`|\"([^\"]+)\"|'([^']+)'", text)
    mentions = []

    def add(raw):
        raw = raw.strip().strip("`\"'").rstrip(",;:，。；：、")
        if raw and raw not in mentions:
            mentions.append(raw)

    for match in quoted:
        value = next((g for g in match.groups() if g is not None), "")
        value = value.strip()
        if value and ("/" in value or value.lower().endswith(".md") or value.startswith(".tmp")):
            add(value)
    # 去掉引号片段，避免裸正则只匹配到空格前的半截
    bare_text = re.sub(r"`[^`]*`|\"[^\"]*\"|'[^']*'", " ", text)
    seg = r"[^\s`\"'，。；、：:,;（）()<>|*?]*"
    comp = r"[^\s`\"'，。；、：:,;（）()<>|*?/]+"
    patterns = [
        re.compile(re.escape(root_n) + "/" + seg),
        re.compile(r"(?<![A-Za-z0-9._/\-])(?:\./)*\.tmp(?:/" + seg + r"|(?![A-Za-z0-9._\-]))"),
        re.compile(r"(?<![A-Za-z0-9._/\-])(?:" + comp + r"/)+(?:" + seg + r")?"),
        re.compile(r"(?<![A-Za-z0-9._/\-])(?:" + comp + r"/)*(?:PLAN|Plan|plan)\.md(?![A-Za-z0-9._\-])",
                   re.IGNORECASE),
    ]
    for pattern in patterns:
        for match in pattern.finditer(bare_text):
            add(match.group(0))
    return mentions


def _add_protection(raw, root, existing):
    if not isinstance(raw, str):
        return
    raw = raw.strip().strip("`\"'")
    if not raw:
        return
    trailing = raw.endswith("/")
    raw_body = raw.rstrip("/")
    if not raw_body:
        return
    path, err = _resolve_raw_under_root(raw_body, root)
    if err:
        return
    is_prefix = trailing or raw_body in (".tmp", "./.tmp")
    if not is_prefix:
        try:
            is_prefix = os.path.isdir(path)
        except OSError:
            is_prefix = False
    if os.path.basename(path).lower() == "plan.md":
        is_prefix = trailing
    item = (path, bool(is_prefix))
    if item not in existing:
        existing.append(item)


def _protect_segment(segment, root, protections):
    for raw in _extract_mentions(segment, root):
        _add_protection(raw, root, protections)


_KEEP_LINE_RE = re.compile(r"^\s*(?:请)?保留\s*[:：]\s*(.+?)\s*$")
_QUOTED_TOKEN_RE = re.compile(r"^(`[^`]+`|\"[^\"]+\"|'[^']+')")


def _unresolved_keep(text, root, path):
    """保留路径抄错时，不把本轮或同会话同类候选交给自动删除。"""
    category = _relative_category(root, path)
    for line in text.splitlines():
        keep = _KEEP_LINE_RE.match(line)
        if not keep:
            continue
        raw = keep.group(1).strip()
        quoted = _QUOTED_TOKEN_RE.match(raw)
        raw = quoted.group(1)[1:-1] if quoted else raw.rstrip("。；;，,")
        target, err = _resolve_raw_under_root(raw.rstrip("/"), root)
        if not err and _relative_category(root, target) == category and not os.path.lexists(target):
            return True
    return False


def _parse_protections(text, root):
    protections = []
    if not isinstance(text, str) or not root:
        return protections
    rest_lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        # 整行「保留：路径」优先精确保留，不按逗号/分号切分，避免切坏含空格或标点的路径
        keep = _KEEP_LINE_RE.match(stripped)
        if keep:
            raw = keep.group(1).strip().rstrip("。；;，,").strip()
            quoted = _QUOTED_TOKEN_RE.match(raw)
            if quoted:
                raw = quoted.group(1)
            _add_protection(raw, root, protections)
            continue
        rest_lines.append(stripped)
    body = "\n".join(rest_lines)
    if not body:
        return protections
    for clause in re.split(r"[\n。；;]+", body):
        clause = clause.strip()
        if not clause:
            continue
        clause = _NEG_KEEP_RE.sub("", clause)
        active_signal = False
        for chunk in re.split(r"[，,、]+", clause):
            chunk = chunk.strip()
            if not chunk:
                continue
            matches = list(_SIGNAL_RE.finditer(chunk))
            has_delete = bool(DELETE_RE.search(chunk))
            if matches:
                pos = 0
                for match in matches:
                    before = chunk[pos:match.start()]
                    if before and not DELETE_RE.search(before):
                        _protect_segment(before, root, protections)
                    pos = match.end()
                after = chunk[pos:]
                if after and DELETE_RE.search(after):
                    active_signal = False
                else:
                    if after:
                        _protect_segment(after, root, protections)
                    active_signal = True
            elif active_signal and not has_delete:
                _protect_segment(chunk, root, protections)
            else:
                active_signal = False
    return protections


def _is_protected_path(path, protections):
    path_n = os.path.normpath(path)
    for protected, is_prefix in protections:
        protected_n = os.path.normpath(protected)
        if path_n == protected_n:
            return True
        if is_prefix and path_n.startswith(protected_n + os.sep):
            return True
    return False


def _select_root(event, message):
    explicit = []
    if isinstance(event, dict):
        input_obj = event.get("input")
        if isinstance(input_obj, dict):
            for key in WORKSPACE_FIELDS:
                value = input_obj.get(key)
                if isinstance(value, str) and value.strip():
                    root = _valid_root(value)
                    if root:
                        explicit.append(root)
        for key in WORKSPACE_FIELDS:
            value = event.get(key)
            if isinstance(value, str) and value.strip():
                root = _valid_root(value)
                if root:
                    explicit.append(root)
    explicit = sorted(set(explicit))
    if len(explicit) == 1:
        return explicit[0]
    if len(explicit) > 1:
        return None
    parts = message.get("parts") if isinstance(message, dict) else None
    cwds = set()
    if isinstance(parts, list):
        for part in parts:
            if not isinstance(part, dict):
                continue
            if not _is_success_bash(part):
                continue
            out = part.get("output")
            cwd = out.get("cwd") if isinstance(out, dict) else None
            if not isinstance(cwd, str):
                continue
            root = _valid_root(cwd)
            if root:
                cwds.add(root)
    if len(cwds) == 1:
        return next(iter(cwds))
    return None


def _parse_task_lines(text):
    """回复中单独的 `cleanup-task: ID [工作区]` 行：本轮新建自动项的唯一关联证据。"""
    found = []
    if not isinstance(text, str):
        return found
    for line in text.splitlines():
        match = TASK_LINE_RE.match(line)
        if not match:
            continue
        task_id = match.group(1).strip().strip("`\"'")
        if not TASK_ID_RE.match(task_id):
            continue
        workspace = (match.group(2) or "").strip().strip("`\"'") or None
        found.append((task_id, workspace))
    return found


def _parse_task_commands(parts):
    """本轮成功的任务命令（sweep.py --task ID --action begin/deliver）也算关联证据。"""
    found = []
    if not isinstance(parts, list):
        return found
    for part in parts:
        if not isinstance(part, dict) or not _is_success_bash(part):
            continue
        inp = part.get("input")
        command = inp.get("command") if isinstance(inp, dict) else None
        tokens = _shell_tokens(command)
        if not tokens:
            continue
        task_id = None
        action = None
        for index, token in enumerate(tokens):
            if token == "--task" and index + 1 < len(tokens):
                task_id = tokens[index + 1]
            elif token.startswith("--task="):
                task_id = token.split("=", 1)[1]
            elif token == "--action" and index + 1 < len(tokens):
                action = tokens[index + 1]
            elif token.startswith("--action="):
                action = token.split("=", 1)[1]
        if (isinstance(task_id, str) and action in ("begin", "deliver")
                and TASK_ID_RE.match(task_id)):
            found.append(task_id)
    return found


def build_hook_plan(event):
    """在内存里解析当前回复事件；返回 None 表示不是可处理事件。"""
    if not isinstance(event, dict) or event.get("hook") != "chat.message.didReceive":
        return None
    empty = {"root": None, "thread_id": "-", "entries": [],
             "protections": [], "protected_candidates": [], "response_text": "",
             "task_lines": [], "task_commands": []}
    thread_id = _safe_thread_id(event)
    input_obj = event.get("input")
    if not isinstance(input_obj, dict):
        return dict(empty, thread_id=thread_id)
    message = input_obj.get("message")
    if not isinstance(message, dict):
        return dict(empty, thread_id=thread_id)
    if "role" in message and message.get("role") != "assistant":
        return dict(empty, thread_id=thread_id)
    root = _select_root(event, message)
    response_text = _response_text(input_obj)
    protections = _parse_protections(response_text, root) if root else []
    entries = []
    protected_candidates = []
    task_lines = _parse_task_lines(response_text)
    parts_raw = message.get("parts")
    task_commands = _parse_task_commands(parts_raw if isinstance(parts_raw, list) else [])
    if not root:
        # 无 workspace/Bash 时不登记新条目；response_text 仅供同线程自动行解析保留指令
        return {"root": None, "thread_id": thread_id, "entries": [],
                "protections": [], "protected_candidates": [],
                "response_text": response_text,
                "task_lines": task_lines, "task_commands": task_commands}
    candidates = {}
    parts = message.get("parts")
    if not isinstance(parts, list):
        parts = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("state") != "output-available":
            continue
        window = _op_window(part)
        if window is None:
            continue
        ptype = _part_type(part)
        if ptype in ("tool-Write", "Write"):
            out = part.get("output")
            inp = part.get("input")
            ok, out_path = _write_success(out)
            if not ok:
                continue
            in_path = inp.get("file_path") if isinstance(inp, dict) else None
            if not isinstance(in_path, str) or not in_path.strip():
                continue
            resolved = []
            bad = False
            for raw in (out_path, in_path):
                path, err = _resolve_raw_under_root(raw, root)
                if err:
                    bad = True
                    break
                resolved.append(path)
            if bad or len(set(resolved)) != 1:
                continue
            path = resolved[0]
            category = _relative_category(root, path)
            if category is None:
                continue
            rec = candidates.setdefault(path, {"path": path, "root": root, "reason": category, "windows": []})
            rec["windows"].append(window)
        elif ptype in ("tool-Bash", "Bash"):
            if not _is_success_bash(part):
                continue
            out = part.get("output")
            cwd = out.get("cwd") if isinstance(out, dict) else None
            cwd = _valid_root(cwd) if isinstance(cwd, str) else None
            if not cwd or cwd != root:
                continue
            inp = part.get("input")
            command = inp.get("command") if isinstance(inp, dict) else None
            if not isinstance(command, str):
                continue
            for token in _command_write_targets(command):
                path, err = _resolve_raw_under_root(token, cwd)
                if err:
                    continue
                category = _relative_category(cwd, path)
                if category is None:
                    continue
                rec = candidates.setdefault(path, {"path": path, "root": cwd, "reason": category, "windows": []})
                rec["windows"].append(window)
    for path, rec in candidates.items():
        if _is_protected_path(path, protections) or _unresolved_keep(response_text, root, path):
            protected_candidates.append(path)
            continue
        st, err = _check_auto_path(root, path)
        if err:
            continue
        if not _birth_in_window(st, rec["windows"]):
            continue
        birth_ns = _birthtime_ns(st)
        if birth_ns is None:
            continue
        meta = {
            "root": root,
            "dev": int(st.st_dev),
            "ino": int(st.st_ino),
            "mtime_ns": int(st.st_mtime_ns),
            "size": int(st.st_size),
            "birth_ns": int(birth_ns),
        }
        entries.append({"path": path, "root": root, "reason": rec["reason"], "meta": meta})
    return {
        "root": root,
        "thread_id": thread_id,
        "entries": entries,
        "protections": protections,
        "protected_candidates": protected_candidates,
        "response_text": response_text,
        "task_lines": task_lines,
        "task_commands": task_commands,
    }


def _encode_auto_note(reason, root, meta):
    pairs = [
        f"root={urllib.parse.quote(root, safe='')}",
        f"dev={meta['dev']}",
        f"ino={meta['ino']}",
        f"mtime_ns={meta['mtime_ns']}",
        f"size={meta['size']}",
        f"birth_ns={meta['birth_ns']}",
    ]
    label = ".tmp" if reason == "tmp" else "PLAN.md"
    return f"自动登记（本轮新建 {label}） {AUTO_MARKER} " + " ".join(pairs)


def _auto_meta_from_note(note):
    """返回 None（非自动行）、{}（自动行但元数据损坏）或元数据 dict。"""
    if AUTO_MARKER not in note:
        return None
    tail = note.split(AUTO_MARKER, 1)[1]
    pairs = dict(AUTO_PAIR_RE.findall(tail))
    required = ("root", "dev", "ino", "mtime_ns", "size", "birth_ns")
    if any(key not in pairs for key in required):
        return {}
    root = urllib.parse.unquote(pairs["root"])
    if not root or not os.path.isabs(root):
        return {}
    meta = {"root": os.path.normpath(root)}
    for key in ("dev", "ino", "mtime_ns", "size", "birth_ns"):
        try:
            value = int(pairs[key])
        except (TypeError, ValueError):
            return {}
        if value < 0:
            return {}
        meta[key] = value
    return meta


def _auto_stat_matches(meta, st):
    if (st.st_dev != meta.get("dev") or st.st_ino != meta.get("ino")
            or st.st_mtime_ns != meta.get("mtime_ns") or st.st_size != meta.get("size")):
        return False
    birth_ns = _birthtime_ns(st)
    if birth_ns is None or birth_ns != meta.get("birth_ns"):
        return False
    return True


def _safe_cell(value):
    return str(value).replace("|", "/").replace("\n", " ").replace("\r", " ").strip()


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


# ---------------------------------------------------------------------------
# 任务级静默清理：状态、身份、保护、到期
# ---------------------------------------------------------------------------


def state_path_for(ledger_path):
    """任务状态文件与会话台账一一对应（由 --ledger 派生），旧脚本不读它。"""
    return os.path.abspath(os.path.expanduser(ledger_path)) + ".tasks.json"


def _fmt_dt(value):
    return value.strftime(TASK_TS_FMT)


def _resolve_now(now):
    """统一时间入口：None/数值/datetime/字符串；便于测试注入确定性时间。

    不对 dt.datetime 做 isinstance 判断，这样测试可以把 sweep.dt.datetime 换成桩。
    """
    if now is None or isinstance(now, bool):
        return dt.datetime.now().replace(microsecond=0)
    if isinstance(now, (int, float)):
        return dt.datetime.fromtimestamp(now)
    if isinstance(now, str):
        parsed = parse_time(now)
        if parsed is not None:
            return parsed
        return dt.datetime.now().replace(microsecond=0)
    return now


def _empty_state():
    return {"version": TASK_STATE_VERSION, "tasks": {}}


def _validate_task_record(key, record):
    if not isinstance(record, dict):
        return False
    task = record.get("task")
    root = record.get("root")
    if not isinstance(task, str) or not isinstance(root, str) or not os.path.isabs(root):
        return False
    if record.get("phase") not in ("open", "begun", "delivered", "accepted"):
        return False
    candidates = record.get("candidates")
    if not isinstance(candidates, list):
        return False
    for cand in candidates:
        if not isinstance(cand, dict):
            return False
        path = cand.get("path")
        if not isinstance(path, str) or not os.path.isabs(path):
            return False
        if cand.get("category") not in TASK_CATEGORIES:
            return False
        if cand.get("state") not in ("pending", "protected", "retired"):
            return False
    protect = record.get("protect")
    if protect is not None and not isinstance(protect, list):
        return False
    return True


def load_task_state(ledger_path):
    """读取任务状态；返回 (state, status)，status 为 ok / missing / corrupt。

    损坏一律不改写、不据此删除任何文件。
    """
    path = state_path_for(ledger_path)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return _empty_state(), "missing"
    except OSError:
        return _empty_state(), "corrupt"
    if not raw.strip():
        return _empty_state(), "missing"
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return _empty_state(), "corrupt"
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), dict):
        return _empty_state(), "corrupt"
    tasks = data["tasks"]
    for key, record in tasks.items():
        if not isinstance(key, str) or not _validate_task_record(key, record):
            return _empty_state(), "corrupt"
    state = _empty_state()
    state["tasks"] = tasks
    return state, "ok"


def save_task_state(ledger_path, state):
    """原子写状态文件；失败返回 False（调用方不应继续删除文件）。"""
    path = state_path_for(ledger_path)
    parent = os.path.dirname(path)
    tmp = path + f".sweep-{os.getpid()}.tmp"
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            if os.path.lexists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False


def _task_key(task, root):
    return f"{task}@{root}"


def _safe_task_root(root):
    """工作区根：绝对路径、目录、非符号链接；返回真实路径用于隔离。"""
    if root is None:
        root = os.getcwd()
    if not isinstance(root, str) or not root.strip():
        return None
    value = _valid_root(root.strip())
    if not value:
        return None
    try:
        real = os.path.realpath(value)
    except OSError:
        return None
    if not os.path.isdir(real):
        return None
    return real


def _controls(ledger_path, trash_log_path):
    ledger = os.path.abspath(os.path.expanduser(ledger_path))
    trash_log = os.path.abspath(os.path.expanduser(trash_log_path))
    state = state_path_for(ledger)
    return {
        ledger, trash_log, state,
        ledger + ".lock", state + ".lock", trash_log + ".lock",
    }


def _is_control_path(path, controls):
    """控制文件（台账/状态/废纸篓日志/锁）与版本库内部路径一律不删。"""
    if not isinstance(path, str) or not path:
        return True
    norm = os.path.normpath(path)
    if norm in controls:
        return True
    parts = norm.split(os.sep)
    if ".git" in parts or ".hg" in parts or ".svn" in parts:
        return True
    return False


def _stat_meta(st):
    return {
        "dev": int(st.st_dev),
        "ino": int(st.st_ino),
        "mtime_ns": int(st.st_mtime_ns),
        "size": int(st.st_size),
        "birth_ns": int(_birthtime_ns(st) or 0),
    }


def _content_digest(path):
    """小文件内容摘要；拿不到返回 ''（不改判为变更）。"""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > DIGEST_LIMIT:
            return ""
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return "sha256:" + digest.hexdigest()
    except OSError:
        return ""


def _meta_matches(meta, st):
    if not isinstance(meta, dict):
        return False
    for key, actual in (("dev", st.st_dev), ("ino", st.st_ino),
                        ("mtime_ns", st.st_mtime_ns), ("size", st.st_size)):
        try:
            expected = int(meta.get(key))
        except (TypeError, ValueError):
            return False
        if expected != int(actual):
            return False
    birth = _birthtime_ns(st)
    stored = meta.get("birth_ns") or 0
    if stored and birth is not None:
        try:
            if int(stored) != int(birth):
                return False
        except (TypeError, ValueError):
            return False
    return True


def _candidate_identity_ok(cand, path, st):
    meta = cand.get("meta")
    if not _meta_matches(meta, st):
        return False
    digest = meta.get("digest") or ""
    if digest:
        current = _content_digest(path)
        if current and current != digest:
            return False
    return True


def _check_task_path(root, path):
    """任务候选路径核对：工作区内普通文件、无符号链接链、非多链接。返回 (lstat, reason)。"""
    if not root or not isinstance(root, str) or not os.path.isabs(root):
        return None, "relative"
    if not isinstance(path, str) or not os.path.isabs(path):
        return None, "relative"
    return _walk_inside_root(os.path.normpath(root), os.path.normpath(path))


def _display_path(path):
    return str(path).replace("\n", " ").replace("\r", " ")


def _task_protections(record):
    """任务保护项：路径本身及其下所有文件都受保护（前缀语义）。"""
    entries = []
    for raw in record.get("protect") or []:
        if not isinstance(raw, str) or not os.path.isabs(raw):
            continue
        norm = os.path.normpath(raw)
        if norm in PROTECTED_PATHS:
            continue
        entries.append((norm, True))
    return entries


def _resolve_task_path(root, raw):
    """把候选/保护参数解析成绝对路径；拒绝相对、越界、控制字符。"""
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw or "|" in raw:
        return None
    if raw.startswith("~"):
        return None
    if any(ch in raw for ch in "*?[]{}"):
        return None
    if not os.path.isabs(raw):
        raw = os.path.join(root, raw)
    norm = os.path.normpath(raw)
    if not os.path.isabs(norm):
        return None
    return norm


def _task_block_reason(record):
    if record.get("hold"):
        return "hold"
    if record.get("frozen"):
        return "frozen"
    return ""


def _new_task_record(task_id, root, source, now):
    return {
        "task": task_id,
        "root": root,
        "source": _safe_cell(source or "-"),
        "phase": "open",
        "hold": False,
        "hold_since": None,
        "frozen": False,
        "created": _fmt_dt(now),
        "updated": _fmt_dt(now),
        "begun_at": None,
        "delivered_at": None,
        "accepted_at": None,
        "anchor": None,
        "marker": 0,
        "delivered_marker": None,
        "protect": [],
        "candidates": [],
    }


def _candidate_due(record, category):
    """静默起点只由任务锚点决定；未交付/返工冻结期间没有到期时间。"""
    anchor = parse_time(record.get("anchor") or "")
    if anchor is None or record.get("frozen"):
        return None
    return _fmt_dt(anchor + TASK_TTL[category])


def _register_candidates(record, items, now, controls):
    """登记/更新候选；身份一致的重复登记不延期、不算变更。返回 (added, updated, rejected)。"""
    added = updated = rejected = 0
    root = record["root"]
    by_path = {c["path"]: c for c in record["candidates"]}
    for path, category in items:
        if _is_control_path(path, controls):
            rejected += 1
            continue
        st, reason = _check_task_path(root, path)
        if reason:
            rejected += 1
            continue
        meta = _stat_meta(st)
        meta["digest"] = _content_digest(path)
        current = by_path.get(path)
        if current is not None and current.get("state") != "retired":
            same = (_meta_matches(current.get("meta"), st)
                    and (current.get("meta") or {}).get("digest") == meta["digest"])
            if same and current.get("category") == category:
                continue
            if same and current.get("category") != category:
                current["category"] = category
                current["due"] = _candidate_due(record, category)
                record["marker"] = int(record.get("marker") or 0) + 1
                updated += 1
                continue
        cand = {
            "path": path,
            "category": category,
            "state": "pending",
            "registered": _fmt_dt(now),
            "delivered": None,
            "due": _candidate_due(record, category),
            "meta": meta,
            "reason": "",
        }
        if current is not None:
            record["candidates"] = [c for c in record["candidates"] if c["path"] != path]
            record["candidates"].append(cand)
            by_path[path] = cand
            updated += 1
        else:
            record["candidates"].append(cand)
            by_path[path] = cand
            added += 1
        record["marker"] = int(record.get("marker") or 0) + 1
    return added, updated, rejected


def _add_protect_paths(record, paths, root, controls):
    """独立保护：只登记保护项，不动期限、不改交付状态、不算验收。"""
    existing = {os.path.normpath(p) for p in record.get("protect") or []
                if isinstance(p, str)}
    added = []
    for raw in paths:
        norm = _resolve_task_path(root, raw)
        if not norm or _is_control_path(norm, controls):
            continue
        if norm in existing:
            continue
        existing.add(norm)
        record.setdefault("protect", []).append(norm)
        added.append(norm)
    return added


def _clean_task_candidates(record, now, dry_run, controls, trash_log_path,
                           extra_protections, items):
    """处理一个任务的到期候选。返回 (due, cleared, kept, changed)。"""
    due = cleared = kept = 0
    changed = False
    block = _task_block_reason(record)
    protections = list(extra_protections) + _task_protections(record)
    remaining = []
    for cand in record.get("candidates") or []:
        path = cand["path"]
        state = cand.get("state")
        if state == "retired":
            remaining.append(cand)
            continue
        if state == "protected" or _is_protected_path(path, protections):
            if state != "protected":
                cand["state"] = "protected"
                changed = True
            kept += 1
            items.append({"path": path, "status": "kept", "reason": "protected",
                          "category": cand.get("category"), "due": cand.get("due") or "-",
                          "task": record.get("task"), "root": record.get("root")})
            remaining.append(cand)
            continue
        due_at = parse_time(cand.get("due") or "")
        if due_at is None:
            kept += 1
            items.append({"path": path, "status": "kept", "reason": "no-anchor",
                          "category": cand.get("category"), "due": "-",
                          "task": record.get("task"), "root": record.get("root")})
            remaining.append(cand)
            continue
        if due_at > now:
            kept += 1
            items.append({"path": path, "status": "kept", "reason": "not-due",
                          "category": cand.get("category"), "due": cand.get("due"),
                          "task": record.get("task"), "root": record.get("root")})
            remaining.append(cand)
            continue
        if block:
            kept += 1
            items.append({"path": path, "status": "kept", "reason": block,
                          "category": cand.get("category"), "due": cand.get("due"),
                          "task": record.get("task"), "root": record.get("root")})
            remaining.append(cand)
            continue
        due += 1
        if not os.path.lexists(path):
            skip_reason, skip_detail = missing_skip_reason(path)
            if skip_reason:
                kept += 1
                items.append({"path": path, "status": "skipped", "reason": skip_reason,
                              "detail": skip_detail, "category": cand.get("category"),
                              "due": cand.get("due"), "task": record.get("task"),
                              "root": record.get("root")})
                remaining.append(cand)
                continue
            if dry_run:
                items.append({"path": path, "status": "would_drop",
                              "category": cand.get("category"), "due": cand.get("due"),
                              "task": record.get("task"), "root": record.get("root")})
                remaining.append(cand)
                continue
            cleared += 1
            changed = True
            items.append({"path": path, "status": "missing",
                          "category": cand.get("category"), "due": cand.get("due"),
                          "task": record.get("task"), "root": record.get("root")})
            continue
        st, reason = _check_task_path(record.get("root") or "", path)
        if reason or _is_control_path(path, controls):
            cand["state"] = "retired"
            cand["reason"] = reason or "control"
            changed = True
            kept += 1
            items.append({"path": path, "status": "rejected",
                          "reason": reason or "control", "category": cand.get("category"),
                          "due": cand.get("due"), "task": record.get("task"),
                          "root": record.get("root")})
            remaining.append(cand)
            continue
        if not _candidate_identity_ok(cand, path, st):
            cand["state"] = "retired"
            cand["reason"] = "changed"
            changed = True
            kept += 1
            items.append({"path": path, "status": "rejected", "reason": "changed",
                          "category": cand.get("category"), "due": cand.get("due"),
                          "task": record.get("task"), "root": record.get("root")})
            remaining.append(cand)
            continue
        if dry_run:
            items.append({"path": path, "status": "would_trash",
                          "category": cand.get("category"), "due": cand.get("due"),
                          "task": record.get("task"), "root": record.get("root")})
            remaining.append(cand)
            continue
        try:
            dest, backend = trash_path(path)
        except Exception as exc:  # 失败就留着，下次再试
            kept += 1
            items.append({"path": path, "status": "error", "reason": str(exc),
                          "category": cand.get("category"), "due": cand.get("due"),
                          "task": record.get("task"), "root": record.get("root")})
            remaining.append(cand)
            continue
        append_trash_log(trash_log_path, path, dest, backend)
        cleared += 1
        changed = True
        items.append({"path": path, "status": "trashed", "trash_path": dest,
                      "backend": backend, "category": cand.get("category"),
                      "due": cand.get("due"), "task": record.get("task"),
                      "root": record.get("root")})
    record["candidates"] = remaining
    return due, cleared, kept, changed


def _strip_task_block(lines):
    """移除上次写入的任务注释块；标记不成对时原样返回（不改台账）。"""
    begin = None
    end = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped == TASK_BLOCK_BEGIN and begin is None:
            begin = index
        elif stripped == TASK_BLOCK_END and begin is not None:
            end = index
            break
    if begin is None or end is None:
        return list(lines)
    return list(lines[:begin]) + list(lines[end + 1:])


def _render_task_block(state):
    """把任务与候选路径写进台账注释块：旧脚本只当普通文本，不会误删这些路径。"""
    tasks = state.get("tasks") or {}
    if not tasks:
        return []
    lines = [TASK_BLOCK_BEGIN + "\n"]
    for key in sorted(tasks):
        record = tasks[key]
        lines.append(
            f"{TASK_BLOCK_PREFIX}task={record.get('task')} root={_display_path(record.get('root'))} "
            f"phase={record.get('phase')} hold={'yes' if record.get('hold') else 'no'} "
            f"frozen={'yes' if record.get('frozen') else 'no'} "
            f"delivered={record.get('delivered_at') or '-'} "
            f"accepted={record.get('accepted_at') or '-'} -->\n")
        for cand in record.get("candidates") or []:
            lines.append(
                f"{TASK_BLOCK_PREFIX}candidate task={record.get('task')} "
                f"cat={cand.get('category')} state={cand.get('state')} "
                f"due={cand.get('due') or '-'} path={_display_path(cand.get('path'))} -->\n")
        for raw in record.get("protect") or []:
            lines.append(
                f"{TASK_BLOCK_PREFIX}protect task={record.get('task')} "
                f"path={_display_path(raw)} -->\n")
    lines.append(TASK_BLOCK_END + "\n")
    return lines


def _read_lines(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.readlines()
    except (FileNotFoundError, OSError):
        return []


def _write_lines_atomic(path, lines):
    tmp = path + f".sweep-{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.writelines(lines)
    os.replace(tmp, path)


def _row_under_protect(path_n, protect_paths):
    for protected in protect_paths:
        if path_n == protected or path_n.startswith(protected + os.sep):
            return True
    return False


def _takeover_rows(lines, root, candidate_map, protect_paths):
    """接管同路径旧条目：同一路径只留一个清理归属，避免新旧脚本同时清理。

    返回 (新行列表, 被接管的路径列表)。自动行要求身份一致且同工作区；
    旧人工行只接管工作区内、被显式点名的同一路径与受保护路径。
    """
    records, _header = _parse_records(lines)
    kept = []
    taken = []
    for rec in records:
        if rec["kind"] != "row":
            kept.append(rec["line"])
            continue
        path_n = os.path.normpath(rec["path"])
        auto_meta = _auto_meta_from_note(rec["note"])
        if auto_meta is None and rec["tier"].strip() in AUTO_TIERS:
            auto_meta = {}
        if _row_under_protect(path_n, protect_paths):
            taken.append(rec["path"])
            continue
        cand = candidate_map.get(path_n)
        if cand is None:
            kept.append(rec["line"])
            continue
        if auto_meta is not None:
            if not auto_meta:
                kept.append(rec["line"])
                continue
            if os.path.normpath(auto_meta["root"]) != os.path.normpath(root):
                kept.append(rec["line"])
                continue
            if not _meta_dict_matches(cand.get("meta") or {}, auto_meta):
                kept.append(rec["line"])
                continue
            taken.append(rec["path"])
            continue
        try:
            common = os.path.commonpath([os.path.normpath(root), path_n])
        except ValueError:
            common = ""
        if common == os.path.normpath(root):
            taken.append(rec["path"])
            continue
        kept.append(rec["line"])
    return kept, taken


def _meta_dict_matches(left, right):
    """两份元数据身份比对（都记录出生时间时要比对）。"""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    for key in ("dev", "ino", "mtime_ns", "size"):
        try:
            if int(left.get(key)) != int(right.get(key)):
                return False
        except (TypeError, ValueError):
            return False
    left_birth = int(left.get("birth_ns") or 0)
    right_birth = int(right.get("birth_ns") or 0)
    if left_birth and right_birth and left_birth != right_birth:
        return False
    return True


def _hook_task_association(plan, state, root):
    """本轮回复与本任务唯一关联：回复行 cleanup-task: ID 或成功的任务命令。

    不按线程合并：同线程多任务各自用稳定 ID 定位，证据不足就返回 None。
    """
    if not plan or not root or state is None:
        return None
    tasks = state.get("tasks") or {}
    ids = []
    for task_id, workspace in plan.get("task_lines") or []:
        if workspace:
            ws_root = _safe_task_root(workspace)
            if ws_root != root:
                continue
        ids.append(task_id)
    if not ids:
        ids = list(plan.get("task_commands") or [])
    unique = []
    for task_id in ids:
        if task_id not in unique and _task_key(task_id, root) in tasks:
            unique.append(task_id)
    if len(unique) != 1:
        return None
    return tasks[_task_key(unique[0], root)]


def _task_owns(state, root, path_n, meta):
    """该路径是否已由某个任务持有同一身份（避免新旧/多任务重复纳入清理）。"""
    if state is None or not isinstance(meta, dict):
        return False
    for record in (state.get("tasks") or {}).values():
        if os.path.normpath(record.get("root") or "") != os.path.normpath(root):
            continue
        for cand in record.get("candidates") or []:
            if cand.get("state") == "retired":
                continue
            if os.path.normpath(cand["path"]) != path_n:
                continue
            if _meta_dict_matches(cand.get("meta") or {}, meta):
                return True
    return False


def _attach_hook_candidate(record, entry, now):
    """本轮新建自动项按明确关联挂到任务上（不写旧式自动行，避免两处同时清理）。"""
    path = os.path.normpath(entry["path"])
    for cand in record.get("candidates") or []:
        if os.path.normpath(cand["path"]) == path and cand.get("state") != "retired":
            return False
    meta = dict(entry.get("meta") or {})
    meta["digest"] = _content_digest(path)
    record.setdefault("candidates", []).append({
        "path": path,
        "category": "work",
        "state": "pending",
        "registered": _fmt_dt(now),
        "delivered": None,
        "due": (_fmt_dt(now + TASK_TTL["work"])
                if not record.get("frozen") and record.get("phase") == "delivered"
                else _candidate_due(record, "work")),
        "meta": meta,
        "reason": "",
    })
    record["marker"] = int(record.get("marker") or 0) + 1
    return True


def run_task(ledger_path, trash_log_path, task, action, root=None, *,
             short=(), work=(), team=(), protect=(), source="-", now=None, dry_run=False):
    """任务级生命周期入口（确定性时间可注入，便于自测）。"""
    ledger_path = os.path.abspath(os.path.expanduser(ledger_path))
    handle, locked = acquire_lock(ledger_path)
    if not locked:
        result = skipped_result(ledger_path, trash_log_path, dry_run)
        result.update({"task": task, "action": action, "status": "skipped", "candidates": []})
        return result
    try:
        result = _run_task_locked(ledger_path, trash_log_path, task, action, root,
                                  short=short, work=work, team=team, protect=protect,
                                  source=source, now=now, dry_run=dry_run)
        result.setdefault("skipped", False)
        return result
    finally:
        release_lock(handle)


def _task_error(base, code, message):
    out = dict(base)
    out.update({"error": code, "line": message, "status": "error"})
    return out


def _run_task_locked(ledger_path, trash_log_path, task, action, root, *, short, work,
                     team, protect, source, now, dry_run):
    now = _resolve_now(now)
    action = (action or "").strip().lower()
    base = {
        "task": task,
        "action": action,
        "root": None,
        "status": "unknown",
        "dry_run": dry_run,
        "ledger": ledger_path,
        "trash_log": os.path.abspath(os.path.expanduser(trash_log_path)),
        "due": 0,
        "cleared": 0,
        "kept": 0,
        "would_clear": 0,
        "items": [],
        "candidates": [],
    }
    if action not in TASK_ACTIONS:
        return _task_error(base, "action",
                           f"未知 action：{action or '(空)'}（可用：{'/'.join(TASK_ACTIONS)}）")
    if not isinstance(task, str) or not TASK_ID_RE.match(task.strip()):
        return _task_error(base, "task", "任务 ID 不合法（1-64 位字母数字与 ._@:-）")
    task_id = task.strip()
    real_root = _safe_task_root(root)
    if not real_root:
        return _task_error(base, "root", "工作区根不合法")
    base["root"] = real_root

    state, state_status = load_task_state(ledger_path)
    if state_status == "corrupt":
        return _task_error(base, "state-corrupt",
                           "任务状态文件损坏，已保守跳过（不改状态、不删文件）")

    tasks = state.setdefault("tasks", {})
    key = _task_key(task_id, real_root)
    record = tasks.get(key)
    created = False
    if record is None and action != "status":
        record = _new_task_record(task_id, real_root, source, now)
        tasks[key] = record
        created = True
    if record is None:
        base.update({"status": "absent", "candidates": [],
                     "line": f"任务 {task_id} 未登记（根：{real_root}）"})
        return base

    if action == "status":
        return _task_status_result(record, now, base)
    if source and source not in ("", "-"):
        record["source"] = _safe_cell(source)

    controls = _controls(ledger_path, trash_log_path)
    before = copy.deepcopy(record)
    items = []

    protect_added = _add_protect_paths(record, list(protect or []), real_root, controls)
    register_specs = []
    for path in short or []:
        norm = _resolve_task_path(real_root, path)
        if norm:
            register_specs.append((norm, "short"))
    for path in work or []:
        norm = _resolve_task_path(real_root, path)
        if norm:
            register_specs.append((norm, "work"))
    for path in team or []:
        norm = _resolve_task_path(real_root, path)
        if norm:
            register_specs.append((norm, "team"))
    added, updated, rejected = _register_candidates(record, register_specs, now, controls)

    phase_note = ""
    if action == "begin":
        record["phase"] = "begun"
        record["frozen"] = True
        record["begun_at"] = record.get("begun_at") or _fmt_dt(now)
        phase_note = "返工/开工中，冻结旧清理直到交付"
    elif action == "deliver":
        repeat = (record.get("phase") == "delivered"
                  and int(record.get("marker") or 0) == int(record.get("delivered_marker") or 0))
        record["phase"] = "delivered"
        record["delivered_at"] = _fmt_dt(now)
        record["frozen"] = False
        if repeat:
            phase_note = "无新变更，不续期"
        else:
            record["anchor"] = _fmt_dt(now)
            record["delivered_marker"] = int(record.get("marker") or 0)
            for cand in record["candidates"]:
                if cand.get("state") in ("pending", "protected"):
                    cand["due"] = _fmt_dt(now + TASK_TTL[cand["category"]])
                    cand["delivered"] = _fmt_dt(now)
            phase_note = "已交付，重置静默起点（short 24h / work 72h / team 168h）"
        if record.get("hold"):
            phase_note += "；显式暂停仍生效"
    elif action == "hold":
        record["hold"] = True
        record["hold_since"] = record.get("hold_since") or _fmt_dt(now)
        phase_note = "已显式暂停（无限期，交付/返工不清除）"
    elif action == "resume":
        was_hold = bool(record.get("hold"))
        record["hold"] = False
        record["hold_since"] = None
        if was_hold:
            for cand in record["candidates"]:
                if cand.get("state") in ("pending", "protected"):
                    cand["due"] = _fmt_dt(now + TASK_TTL[cand["category"]])
            record["anchor"] = _fmt_dt(now)
        phase_note = "已恢复计时" if was_hold else "当前没有显式暂停"
    elif action == "accept":
        if record.get("hold"):
            return _task_error(base, "hold",
                               "任务处于显式暂停，不能提前验收清理（先 resume）")
        if record.get("frozen") or record.get("phase") == "begun":
            return _task_error(base, "rework",
                               "任务正在返工/尚未交付，不能提前验收清理（先 deliver）")
        if not record.get("delivered_at") or record.get("phase") not in ("delivered", "accepted"):
            return _task_error(base, "undelivered",
                               "任务尚未交付，无法验收清理（先 deliver）")
        record["phase"] = "accepted"
        record["accepted_at"] = _fmt_dt(now)
        for cand in record["candidates"]:
            if cand.get("state") == "pending":
                cand["due"] = _fmt_dt(now)
                cand["accepted"] = True
        phase_note = "已验收，确认的候选可提前清理"
    elif action == "protect":
        if not protect_added:
            if not (protect or []):
                return _task_error(base, "protect-missing",
                                   "--action protect 需要至少一个 --protect 路径")
            phase_note = "保护路径无变化（无效或已登记）"
        else:
            phase_note = "已加保护（不改期限、不交付、不算验收）"

    record["updated"] = _fmt_dt(now)

    due = cleared = kept = 0
    task_items = []
    cleanup_changed = False
    if action not in ("status", "protect"):
        due, cleared, kept, cleanup_changed = _clean_task_candidates(
            record, now, dry_run, controls, trash_log_path, [], task_items)
    items.extend(task_items)
    record["updated"] = _fmt_dt(now)

    state_dirty = (record != before) or created
    if dry_run:
        state_dirty = False

    # 台账：接管同路径旧条目 + 重写任务注释块
    ledger_lines = _read_lines(ledger_path)
    ledger_changed = False
    taken = []
    new_lines = list(ledger_lines)
    if not dry_run:
        candidate_map = {
            os.path.normpath(c["path"]): c for c in record["candidates"]
            if c.get("state") != "retired"
        }
        protect_paths = [os.path.normpath(p) for p in record.get("protect") or []
                         if isinstance(p, str)]
        new_lines, taken = _takeover_rows(new_lines, real_root, candidate_map, protect_paths)
        body = _strip_task_block(new_lines)
        block = _render_task_block(state)
        if body and not body[-1].endswith("\n"):
            body[-1] = body[-1] + "\n"
        if not body and block:
            body = [LEDGER_HEADER]
        new_lines = body + block
        ledger_changed = new_lines != ledger_lines

    if state_dirty and not dry_run:
        if not save_task_state(ledger_path, state):
            return _task_error(base, "state-write", "任务状态写入失败，已保守跳过（未删文件）")
    if ledger_changed and not dry_run:
        try:
            _write_lines_atomic(ledger_path, new_lines)
        except OSError as exc:
            base["ledger_error"] = str(exc)

    candidates_view = []
    for cand in record.get("candidates") or []:
        candidates_view.append({
            "path": cand["path"],
            "category": cand.get("category"),
            "state": cand.get("state"),
            "due": cand.get("due") or "-",
            "reason": cand.get("reason") or "",
        })

    summary_parts = [f"任务 {task_id}（{real_root}）"]
    if phase_note:
        summary_parts.append(phase_note)
    if created:
        summary_parts.insert(1, "新建")
    if added:
        summary_parts.append(f"新登记 {added}")
    if updated:
        summary_parts.append(f"重新纳入 {updated}")
    if rejected:
        summary_parts.append(f"拒绝 {rejected}")
    if protect_added:
        summary_parts.append("保护 " + "、".join(protect_added))
    if taken:
        summary_parts.append(f"接管旧条目 {len(taken)}：" + "；".join(taken))
    summary_parts.append(f"到期 {due} / 清 {cleared} / 留 {kept}")
    if dry_run:
        summary_parts.append(f"dry-run：将清 {sum(1 for it in items if it['status'] in ('would_trash', 'would_drop'))}，未改动")
    moved = [it for it in items if it["status"] == "trashed"]
    if moved:
        summary_parts.append("已移入废纸篓/回收站：" + "；".join(
            f'{it["path"]} → {it.get("trash_path", "")}' for it in moved))
    rejected_items = [it for it in items if it["status"] == "rejected"]
    if rejected_items:
        summary_parts.append("核验未过（保留文件）：" + "；".join(
            f'{it["path"]}（{it.get("reason", "")}）' for it in rejected_items))
    held_items = [it for it in items if it.get("reason") in ("hold", "frozen", "protected")]
    if held_items:
        summary_parts.append("未清理（保护/暂停/冻结）：" + "；".join(it["path"] for it in held_items))

    base.update({
        "status": record.get("phase"),
        "state": record.get("phase"),
        "hold": bool(record.get("hold")),
        "frozen": bool(record.get("frozen")),
        "created": created,
        "delivered_at": record.get("delivered_at"),
        "accepted_at": record.get("accepted_at"),
        "source": record.get("source"),
        "registered": added,
        "updated_candidates": updated,
        "rejected": rejected,
        "protected_added": protect_added,
        "taken_over": taken,
        "due": due,
        "cleared": cleared,
        "kept": kept,
        "would_clear": sum(1 for it in items if it["status"] in ("would_trash", "would_drop")),
        "items": items,
        "candidates": candidates_view,
        "blocked": _task_block_reason(record),
        "line": " ｜ ".join(summary_parts),
    })
    return base


def _task_status_result(record, now, base):
    view = []
    due_count = 0
    block = _task_block_reason(record)
    for cand in record.get("candidates") or []:
        due_at = parse_time(cand.get("due") or "")
        state = cand.get("state")
        if state == "pending" and due_at is not None and due_at <= now:
            due_count += 1
            state = "due" if not block else f"due-{block}"
        view.append({
            "path": cand["path"],
            "category": cand.get("category"),
            "state": state,
            "due": cand.get("due") or "-",
            "reason": cand.get("reason") or "",
        })
    phase_text = {
        "open": "已登记未交付",
        "begun": "返工/开工中（冻结）",
        "delivered": "已交付",
        "accepted": "已验收",
    }.get(record.get("phase"), record.get("phase"))
    if record.get("hold"):
        phase_text += "·显式暂停"
    parts = [f"任务 {record.get('task')}（{record.get('root')}）", phase_text]
    parts.append(f"候选 {len(view)} / 到期 {due_count}")
    if view:
        parts.append("；".join(
            f'{c["path"]}（{c["category"]}，{c["state"]}，到期 {c["due"]}）' for c in view))
    if record.get("protect"):
        parts.append("保护：" + "；".join(record["protect"]))
    base.update({
        "status": record.get("phase"),
        "state": record.get("phase"),
        "hold": bool(record.get("hold")),
        "frozen": bool(record.get("frozen")),
        "delivered_at": record.get("delivered_at"),
        "accepted_at": record.get("accepted_at"),
        "source": record.get("source"),
        "due": due_count,
        "cleared": 0,
        "kept": len(view),
        "would_clear": 0,
        "items": [],
        "candidates": view,
        "blocked": block,
        "protect": list(record.get("protect") or []),
        "line": " ｜ ".join(parts),
    })
    return base


def run(ledger_path, trash_log_path, dry_run, hook_event=None, now=None):
    ledger_path = os.path.abspath(os.path.expanduser(ledger_path))
    handle, locked = acquire_lock(ledger_path)
    if not locked:
        return skipped_result(ledger_path, trash_log_path, dry_run)
    try:
        result = _run_locked(ledger_path, trash_log_path, dry_run,
                             hook_event=hook_event, now=now)
        result.setdefault("skipped", False)
        return result
    finally:
        release_lock(handle)


def _parse_records(lines):
    records = []
    columns = dict(DEFAULT_COLUMNS)
    header_present = False
    for line in lines:
        cells = split_row(line)
        rec = {"line": line, "kind": "text", "cells": cells}
        if cells:
            hm = header_map(cells)
            if hm:
                columns = {**DEFAULT_COLUMNS, **hm}
                rec["kind"] = "header"
                header_present = True
            elif not is_separator(cells) and len(cells) >= 4:
                def col(key):
                    idx = columns.get(key)
                    return cells[idx].strip() if idx is not None and idx < len(cells) else ""

                path = col("path").strip("`").strip()
                if path and cells[0].strip().lower() not in ("路径", "path"):
                    rec.update({
                        "kind": "row",
                        "path": path,
                        "project": col("project"),
                        "tier": col("tier"),
                        "delivered": col("delivered"),
                        "due": col("due"),
                        "source": col("source"),
                        "note": col("note"),
                    })
        records.append(rec)
    return records, header_present


def _run_locked(ledger_path, trash_log_path, dry_run, hook_event=None, now=None):
    if now is None:
        now = dt.datetime.now()
    elif isinstance(now, (int, float)):
        now = dt.datetime.fromtimestamp(now)
    task_state, task_state_status = load_task_state(ledger_path)
    if task_state_status == "corrupt":
        # 状态读不出来时保护项未知：不删文件、不改台账、也不补登自动项
        result = skipped_result(ledger_path, trash_log_path, dry_run)
        result.update({"skipped": True, "conservative": True, "state": "corrupt",
                       "line": "任务状态文件损坏，已保守跳过（不改台账、不删文件）"})
        return result
    hook_plan = build_hook_plan(hook_event) if hook_event is not None else None
    protections = hook_plan["protections"] if hook_plan else []
    entries = hook_plan["entries"] if hook_plan else []
    protected_candidates = hook_plan["protected_candidates"] if hook_plan else []
    thread_id = hook_plan.get("thread_id", "-") if hook_plan else "-"
    task_protects = []
    for _key, _record in (task_state.get("tasks") or {}).items():
        task_protects.extend(_task_protections(_record))

    try:
        with open(ledger_path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        lines = []

    records, header_present = _parse_records(lines)
    existing_paths = {
        os.path.normpath(rec["path"]) for rec in records if rec["kind"] == "row"
    }

    kept_lines = []
    items = []
    auto_events = []
    due = cleared = 0
    auto_cancelled = auto_retracted = 0
    changed = False

    for rec in records:
        if rec["kind"] != "row":
            kept_lines.append(rec["line"])
            continue
        path = rec["path"]
        project = rec["project"]
        tier = rec["tier"]
        due_text = rec["due"]
        note = rec["note"]
        auto_meta = _auto_meta_from_note(note)
        if auto_meta is None and tier.strip() in AUTO_TIERS:
            auto_meta = {}
        path_n = os.path.normpath(path)

        row_protections = protections
        if (auto_meta and hook_plan and hook_plan.get("root") is None
                and thread_id not in ("", "-") and rec["source"] == thread_id):
            # 无 workspace/Bash 的文字回复：只用该行原 root 解析明确保留指令撤销，不用于登记
            row_protections = _parse_protections(hook_plan.get("response_text", ""),
                                                 auto_meta["root"])
        uncertain_keep = (auto_meta and hook_plan and thread_id not in ("", "-")
                          and rec["source"] == thread_id
                          and hook_plan.get("root") in (None, auto_meta["root"])
                          and _unresolved_keep(hook_plan.get("response_text", ""), auto_meta["root"], path_n))
        if auto_meta is not None and (_is_protected_path(path_n, row_protections)
                                      or _is_protected_path(path_n, task_protects)
                                      or uncertain_keep):
            if dry_run:
                kept_lines.append(rec["line"])
                items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                              "status": "kept", "reason": "protected"})
                auto_events.append({"path": path, "status": "protected-dry-run"})
            else:
                auto_retracted += 1
                changed = True
                auto_events.append({"path": path, "status": "protected-retracted"})
            continue

        due_at = parse_time(due_text)
        if due_at is None or due_at > now:
            kept_lines.append(rec["line"])
            items.append({"path": path, "project": project, "tier": tier, "due": due_text, "status": "kept"})
            continue
        due += 1

        if auto_meta is not None:
            if not auto_meta:
                if dry_run:
                    kept_lines.append(rec["line"])
                    items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                                  "status": "rejected", "reason": "auto-metadata"})
                else:
                    auto_cancelled += 1
                    changed = True
                    auto_events.append({"path": path, "status": "cancelled", "reason": "auto-metadata"})
                continue
            ok, reason = check_path_safe(path)
            if not ok:
                if dry_run:
                    kept_lines.append(rec["line"])
                    items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                                  "status": "rejected", "reason": reason})
                else:
                    auto_cancelled += 1
                    changed = True
                    auto_events.append({"path": path, "status": "cancelled", "reason": "auto-" + reason})
                continue
            exists = os.path.lexists(path)
            if exists:
                st, verify_reason = _check_auto_path(auto_meta["root"], path)
                if not verify_reason and not _auto_stat_matches(auto_meta, st):
                    verify_reason = "changed"
                if not verify_reason and _relative_category(auto_meta["root"], path) is None:
                    verify_reason = "outside"
                if verify_reason:
                    if dry_run:
                        kept_lines.append(rec["line"])
                        items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                                      "status": "rejected", "reason": "auto-" + verify_reason})
                    else:
                        auto_cancelled += 1
                        changed = True
                        auto_events.append({"path": path, "status": "cancelled",
                                            "reason": "auto-" + verify_reason})
                    continue
                if dry_run:
                    items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                                  "status": "would_trash"})
                    changed = True
                    continue
                try:
                    dest, backend = trash_path(path)
                except Exception as exc:  # 失败就留着，下次再试
                    kept_lines.append(rec["line"])
                    items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                                  "status": "error", "reason": str(exc)})
                    continue
                append_trash_log(trash_log_path, path, dest, backend)
                cleared += 1
                changed = True
                items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                              "status": "trashed", "trash_path": dest, "backend": backend})
                continue
            skip_reason, skip_detail = missing_skip_reason(path)
            if skip_reason:
                kept_lines.append(rec["line"])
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

        ok, reason = check_path_safe(path)
        if not ok:
            kept_lines.append(rec["line"])
            items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                          "status": "rejected", "reason": reason})
            continue
        exists = os.path.lexists(path)
        if exists and os.path.islink(path):
            kept_lines.append(rec["line"])
            items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                          "status": "rejected", "reason": "symlink"})
            continue
        if not exists:
            skip_reason, skip_detail = missing_skip_reason(path)
            if skip_reason:
                kept_lines.append(rec["line"])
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
            kept_lines.append(rec["line"])
            items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                          "status": "error", "reason": str(exc)})
            continue
        append_trash_log(trash_log_path, path, dest, backend)
        cleared += 1
        changed = True
        items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                      "status": "trashed", "trash_path": dest, "backend": backend})

    # --- 任务级静默清理：到期候选（保护/暂停/冻结优先） -------------------
    task_items = []
    task_due = task_cleared = task_kept = 0
    task_changed = False
    tasks = task_state.get("tasks") or {}
    if tasks:
        task_controls = _controls(ledger_path, trash_log_path)
        for _key in sorted(tasks):
            record = tasks[_key]
            d, c, k, ch = _clean_task_candidates(
                record, now, dry_run, task_controls, trash_log_path,
                protections + task_protects, task_items)
            task_due += d
            task_cleared += c
            task_kept += k
            task_changed = task_changed or ch
        if task_changed and not dry_run:
            if not save_task_state(ledger_path, task_state):
                task_items.append({"path": "", "status": "error",
                                   "reason": "任务状态写入失败"})
                task_changed = False

    auto_registered = 0
    auto_would_register = 0
    auto_attached = 0
    auto_protected = len(protected_candidates)
    for path in protected_candidates:
        auto_events.append({"path": path, "status": "protected"})
    assoc_task = (_hook_task_association(hook_plan, task_state, hook_plan.get("root"))
                  if hook_plan else None)
    new_rows = []
    seen_new = set()
    for entry in entries:
        path_n = os.path.normpath(entry["path"])
        if path_n in existing_paths or path_n in seen_new:
            continue
        if _is_protected_path(path_n, protections) or _is_protected_path(path_n, task_protects):
            auto_protected += 1
            auto_events.append({"path": entry["path"], "status": "protected"})
            continue
        if _task_owns(task_state, entry["root"], path_n, entry["meta"]):
            # 该路径已由某个任务持有同一身份：不再写旧式自动行，避免两处同时清理
            auto_events.append({"path": entry["path"], "status": "already-owned"})
            continue
        if assoc_task is not None:
            if dry_run:
                auto_would_register += 1
                auto_events.append({"path": entry["path"], "status": "would-attach",
                                    "task": assoc_task.get("task")})
                continue
            if _attach_hook_candidate(assoc_task, entry, now):
                auto_attached += 1
                if save_task_state(ledger_path, task_state):
                    auto_events.append({"path": entry["path"], "status": "attached",
                                        "task": assoc_task.get("task")})
                else:
                    auto_attached -= 1
            continue
        seen_new.add(path_n)
        if dry_run:
            auto_would_register += 1
            auto_events.append({"path": entry["path"], "status": "would-register"})
            continue
        delivered_at = now.replace(second=0, microsecond=0)
        if now > delivered_at:
            delivered_at += dt.timedelta(minutes=1)
        delivered = delivered_at.strftime("%Y-%m-%d %H:%M")
        due_time = (delivered_at + AUTO_TTL).strftime("%Y-%m-%d %H:%M")
        project = _safe_cell(os.path.basename(entry["root"]) or "-")
        note = _encode_auto_note(entry["reason"], entry["root"], entry["meta"])
        source = _safe_cell(thread_id)
        new_rows.append(
            f"| {entry['path']} | {project} | {AUTO_TIER} | {delivered} | {due_time} | {source} | {note} |\n"
        )
        auto_registered += 1
        auto_events.append({"path": entry["path"], "status": "registered"})

    if new_rows:
        if not header_present:
            kept_lines.insert(0, LEDGER_HEADER)
        elif kept_lines and not kept_lines[-1].endswith("\n"):
            kept_lines[-1] += "\n"
        kept_lines.extend(new_rows)
        changed = True

    if not dry_run:
        # 任务块写进台账注释：路径可查，旧脚本只当普通文本、不会误删这些行
        body = _strip_task_block(kept_lines)
        block = _render_task_block(task_state)
        if body and not body[-1].endswith("\n"):
            body[-1] = body[-1] + "\n"
        if not body and block:
            body = [LEDGER_HEADER]
        rendered = body + block
        if rendered != kept_lines:
            kept_lines = rendered
            changed = True

    if changed and not dry_run:
        tmp = ledger_path + f".sweep-{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.writelines(kept_lines)
        os.replace(tmp, ledger_path)

    due += task_due
    cleared += task_cleared
    kept = (auto_registered + task_kept +
            sum(1 for it in items if it["status"] in ("kept", "rejected", "error", "skipped")))
    would = sum(1 for it in items if it["status"] in ("would_trash", "would_drop"))
    summary = f"到期 {due} / 清 {cleared} / 留 {kept}"
    moved = [it for it in items if it["status"] == "trashed"]
    dropped = [it for it in items if it["status"] == "missing"]
    if dry_run:
        summary += f"（dry-run：将清 {would}，台账未改）"
        if auto_would_register:
            summary += f" ｜ 将自动登记 {auto_would_register}"
    if auto_registered:
        summary += f" ｜ 自动登记 {auto_registered}"
    if auto_attached:
        summary += f" ｜ 关联任务 {auto_attached}"
    if task_items:
        moved_task = [it for it in task_items if it["status"] == "trashed"]
        if moved_task:
            summary += " ｜ 任务到期清理：" + "；".join(
                f'{it["path"]} → {it.get("trash_path", "")}' for it in moved_task)
        blocked = [it for it in task_items
                   if it.get("reason") in ("hold", "frozen", "protected")]
        if blocked:
            summary += " ｜ 任务未清（保护/暂停/冻结）：" + "；".join(
                f'{it["path"]}（{it["reason"]}）' for it in blocked)
        task_rejected = [it for it in task_items if it["status"] == "rejected"]
        if task_rejected:
            summary += " ｜ 任务候选核验未过（保留）：" + "；".join(
                f'{it["path"]}（{it.get("reason", "")}）' for it in task_rejected)
        if dry_run and any(it["status"] in ("would_trash", "would_drop") for it in task_items):
            summary += " ｜ 任务将清：" + "；".join(
                it["path"] for it in task_items if it["status"] in ("would_trash", "would_drop"))
    if auto_protected:
        summary += f" ｜ 保护未登记 {auto_protected}"
    if auto_retracted:
        summary += f" ｜ 保护撤销 {auto_retracted}"
    if auto_cancelled:
        summary += f" ｜ 自动项核验未过 {auto_cancelled}（未删）"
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
        "auto_events": auto_events,
        "auto_registered": auto_registered,
        "auto_would_register": auto_would_register,
        "auto_protected": auto_protected,
        "auto_retracted": auto_retracted,
        "auto_cancelled": auto_cancelled,
        "auto_attached": auto_attached,
        "task_items": task_items,
        "task_cleared": task_cleared,
        "task_due": task_due,
        "line": summary,
    }


def read_hook_event(stream):
    if stream is None:
        return None
    try:
        if hasattr(stream, "isatty") and stream.isatty():
            return None
    except Exception:
        pass
    try:
        raw = stream.read()
    except Exception:
        return None
    if not raw or not raw.strip():
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _build_parser():
    parser = argparse.ArgumentParser(description="cleanup 台账到期清扫：到期条目移入废纸篓/回收站")
    parser.add_argument("--ledger", default=DEFAULT_LEDGER, help="台账路径（默认 ~/.agents/cleanup-ledger.md）")
    parser.add_argument("--trash-log", default=DEFAULT_TRASH_LOG, help="移入废纸篓日志（默认 ~/.agents/cleanup-trash.log）")
    parser.add_argument("--dry-run", action="store_true", help="只报不做，不改台账、不移动文件")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--alma-hook", action="store_true",
                        help="从 stdin 读取 Alma chat.message.didReceive 事件并补登记（仅在内存处理）")
    # --- 任务级静默清理 ---
    parser.add_argument("--task", default=None, help="任务 ID（配合 --action，同会话多任务靠它区分）")
    parser.add_argument("--action", default=None,
                        help="任务动作：" + "/".join(TASK_ACTIONS))
    parser.add_argument("--root", default=None, help="工作区根（默认当前目录）")
    parser.add_argument("--source", default="-", help="来源线程标识（仅记录，不用于关联任务）")
    parser.add_argument("--short", action="append", default=[], metavar="PATH",
                        help="短保候选，可重复；交付后 24 小时")
    parser.add_argument("--work", action="append", default=[], metavar="PATH",
                        help="工作候选，可重复；交付后 72 小时")
    parser.add_argument("--team", action="append", default=[], metavar="PATH",
                        help="协作候选（线程/服务上下文副本），可重复；交付后 168 小时")
    parser.add_argument("--protect", action="append", default=[], metavar="PATH",
                        help="保护路径（文件或目录），可重复；保护优先，不清理")
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.action is not None or args.task is not None:
        if not args.action:
            parser.error("--task 需要配合 --action " + "/".join(TASK_ACTIONS))
        if not args.task:
            parser.error("--action 需要配合 --task ID")
        result = run_task(args.ledger, args.trash_log, args.task, args.action, args.root,
                          short=args.short, work=args.work, team=args.team,
                          protect=args.protect, source=args.source, dry_run=args.dry_run)
    else:
        hook_event = read_hook_event(sys.stdin) if args.alma_hook else None
        result = run(args.ledger, args.trash_log, args.dry_run, hook_event=hook_event)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result.get("line", ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())

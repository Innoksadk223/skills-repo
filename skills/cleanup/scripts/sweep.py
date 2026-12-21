#!/usr/bin/env python3
"""cleanup 台账到期清扫：读台账，到期条目移入废纸篓/回收站，删掉已处理行。

只依赖标准库。无交互、幂等，可由 cleanup 技能、Alma hooks、launchd 重复调用。
台账列为：路径｜项目｜档位｜交付时间｜到期时间｜来源线程｜说明（按表头名取列，缺表头时按此顺序）。
--alma-hook 从 stdin 读取 Alma chat.message.didReceive 事件，在内存中核对本轮证据后补登记
本轮新建的 .tmp/ 普通文件和过程计划（72 小时）；事件里的消息、命令和回复内容不落盘。
"""

import argparse
import datetime as dt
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


def build_hook_plan(event):
    """在内存里解析当前回复事件；返回 None 表示不是可处理事件。"""
    if not isinstance(event, dict) or event.get("hook") != "chat.message.didReceive":
        return None
    empty = {"root": None, "thread_id": "-", "entries": [],
             "protections": [], "protected_candidates": [], "response_text": ""}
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
    if not root:
        # 无 workspace/Bash 时不登记新条目；response_text 仅供同线程自动行解析保留指令
        return {"root": None, "thread_id": thread_id, "entries": [],
                "protections": [], "protected_candidates": [],
                "response_text": response_text}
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
    hook_plan = build_hook_plan(hook_event) if hook_event is not None else None
    protections = hook_plan["protections"] if hook_plan else []
    entries = hook_plan["entries"] if hook_plan else []
    protected_candidates = hook_plan["protected_candidates"] if hook_plan else []
    thread_id = hook_plan.get("thread_id", "-") if hook_plan else "-"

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
        if auto_meta is not None and (_is_protected_path(path_n, row_protections) or uncertain_keep):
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

    auto_registered = 0
    auto_would_register = 0
    auto_protected = len(protected_candidates)
    for path in protected_candidates:
        auto_events.append({"path": path, "status": "protected"})
    new_rows = []
    seen_new = set()
    for entry in entries:
        path_n = os.path.normpath(entry["path"])
        if path_n in existing_paths or path_n in seen_new:
            continue
        if _is_protected_path(path_n, protections):
            auto_protected += 1
            auto_events.append({"path": entry["path"], "status": "protected"})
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

    if changed and not dry_run:
        tmp = ledger_path + f".sweep-{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.writelines(kept_lines)
        os.replace(tmp, ledger_path)

    kept = auto_registered + sum(1 for it in items if it["status"] in ("kept", "rejected", "error", "skipped"))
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


def main(argv=None):
    parser = argparse.ArgumentParser(description="cleanup 台账到期清扫：到期条目移入废纸篓/回收站")
    parser.add_argument("--ledger", default=DEFAULT_LEDGER, help="台账路径（默认 ~/.agents/cleanup-ledger.md）")
    parser.add_argument("--trash-log", default=DEFAULT_TRASH_LOG, help="移入废纸篓日志（默认 ~/.agents/cleanup-trash.log）")
    parser.add_argument("--dry-run", action="store_true", help="只报不做，不改台账、不移动文件")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--alma-hook", action="store_true",
                        help="从 stdin 读取 Alma chat.message.didReceive 事件并补登记（仅在内存处理）")
    args = parser.parse_args(argv)
    hook_event = read_hook_event(sys.stdin) if args.alma_hook else None
    result = run(args.ledger, args.trash_log, args.dry_run, hook_event=hook_event)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result["line"])
    return 0


if __name__ == "__main__":
    sys.exit(main())

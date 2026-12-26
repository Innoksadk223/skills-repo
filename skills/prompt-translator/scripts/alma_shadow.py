#!/usr/bin/env python3
"""Alma chat.message.willSend shadow observer.

Reads the Alma hook JSON payload from stdin, runs the read-only probe within a
strict time budget, appends a privacy-preserving metric line to
~/.cache/prompt-translator/shadow_log.jsonl, and always writes exactly `{}` to
stdout with exit status 0. It never returns `updatedInput` and never modifies
the user's message.
"""

import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BUDGET_MS = 300
STARTUP_RESERVE_MS = 50
LOG_RESERVE_MS = 10
MIN_SUBPROCESS_MS = 30

TOOL = Path.home() / ".agents/skills/prompt-translator/scripts/translator_tool.py"
LOG_PATH = Path.home() / ".cache/prompt-translator/shadow_log.jsonl"
PYTHON = "/usr/bin/python3"
TEST_DELAY_ENV = "ALMA_SHADOW_TEST_DELAY_MS"


def _utc_ts():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _append_log(entry):
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        fd = os.open(str(LOG_PATH), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _test_delay_ms():
    raw = os.environ.get(TEST_DELAY_ENV, "").strip()
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _run_probe(raw, content, thread_id, remaining_ms):
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop(TEST_DELAY_ENV, None)

    delay_ms = _test_delay_ms()
    stdin_text = None
    if delay_ms > 0:
        # Test-only switch: exercise the timeout path with a genuinely slow child.
        cmd = ["/bin/sleep", "{:.3f}".format(delay_ms / 1000.0)]
    elif isinstance(thread_id, str) and thread_id.strip():
        # Real Alma path: preserve the full host payload so probe applies its
        # own cron-thread, parts and source isolation.
        cmd = [PYTHON, "-B", str(TOOL), "probe", "--format", "json"]
        stdin_text = raw
    else:
        # Isolated fake payload without a host thread id.
        cmd = [PYTHON, "-B", str(TOOL), "probe", "--query=" + content, "--format", "json"]

    timeout_s = max(MIN_SUBPROCESS_MS, remaining_ms) / 1000.0
    kwargs = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout_s,
        "env": env,
    }
    if stdin_text is not None:
        kwargs["input"] = stdin_text
    else:
        kwargs["stdin"] = subprocess.DEVNULL
    try:
        proc = subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except Exception:
        return None, "probe_exec_failed"

    if proc.returncode != 0:
        return None, "probe_exit_nonzero"
    out = (proc.stdout or "").strip()
    if not out:
        return None, "empty_probe_output"
    try:
        obj = json.loads(out)
    except Exception:
        return None, "invalid_probe_json"
    if not isinstance(obj, dict) or not isinstance(obj.get("candidates"), list):
        return None, "bad_probe_output"
    return obj, None


def _handle(raw, entry, start):
    if not raw.strip():
        entry["error"] = "empty_stdin"
        return
    try:
        payload = json.loads(raw)
    except Exception:
        entry["error"] = "invalid_json"
        return
    if not isinstance(payload, dict):
        entry["error"] = "invalid_payload"
        return
    inp = payload.get("input")
    if not isinstance(inp, dict):
        entry["error"] = "invalid_payload"
        return

    thread_id = inp.get("threadId")
    if not isinstance(thread_id, str) or not thread_id.strip():
        outer_tid = payload.get("threadId")
        thread_id = outer_tid if isinstance(outer_tid, str) and outer_tid.strip() else None
    if thread_id:
        entry["threadId"] = thread_id

    content = inp.get("content")
    if not isinstance(content, str):
        entry["error"] = "invalid_content"
        return
    entry["chars"] = len(content)
    if content:
        entry["h20"] = hashlib.sha256(content[:20].encode("utf-8", "replace")).hexdigest()[:16]

    elapsed_ms = (time.monotonic() - start) * 1000.0
    remaining_ms = BUDGET_MS - STARTUP_RESERVE_MS - LOG_RESERVE_MS - elapsed_ms
    if remaining_ms < MIN_SUBPROCESS_MS:
        entry["error"] = "budget_exhausted"
        return

    result, err = _run_probe(raw, content, thread_id, remaining_ms)
    if err:
        entry["error"] = err
        return

    cands = result["candidates"]
    entry["candidates"] = len(cands)
    if cands and isinstance(cands[0], dict):
        name = str(cands[0].get("name") or "")
        action = str(cands[0].get("action") or "")
        if name:
            entry["top"] = name + ("/" + action if action else "")
    entry["ok"] = True


def main():
    start = time.monotonic()
    entry = {
        "ts": _utc_ts(),
        "threadId": None,
        "chars": 0,
        "candidates": None,
        "top": None,
        "latency_ms": 0.0,
        "ok": False,
        "error": None,
        "h20": None,
    }
    try:
        raw = sys.stdin.read()
        _handle(raw, entry, start)
    except BaseException:
        entry["ok"] = False
        entry["error"] = entry.get("error") or "unexpected_exception"
    entry["latency_ms"] = round((time.monotonic() - start) * 1000.0, 1)
    _append_log(entry)
    try:
        sys.stdout.write("{}\n")
        sys.stdout.flush()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Small independent clarification regression (read-only).

Purpose
-------
Reproduce the two mountain-scene description mismatches seen in real Pi runs:
  - "我想给网页加个效果，往下滑的时候，山像是留在后面。先讨论需求，一句话，不操作项目。"
    must NOT return 黏性融合 (and its no-tail / pure variants are checked too)
  - "往下滑，字跑得快，后面的山也挪，但只挪一点。先讨论需求，一句话，不操作项目。"
    must NOT return 希克定律 (and its pure variant is checked too)

It also covers, in the same small suite:
  - relevant weak description matches appearing together (视差滚动 + 事件防抖)
  - a relevant weak match appearing together with a bad mountain weak match
  - dual-sense 防抖 (影像防抖 + 事件防抖 + ambiguous=true)
  - 停输与回车 (事件防抖, not 影像防抖)
  - negation / excluded clues
  - no-output cases (谢谢 / 闲聊 / 概念问答 / 只有元指令)

Rules
-----
- Read-only: only invokes `translator_tool.py probe` against the existing local
  index. Never builds, writes, or deletes the index or Wiki. Index and script
  SHA256 are compared before/after.
- Does not hardcode implementation details; tests only observable outputs from
  `--query --format json`, `--query --format brief`, and Pi stdin
  (`source=pi`, `--format pi`).
- Does not pass by empty results: positive cases require named candidates with
  full plain in the same brief/Pi line (a meaningful leading sentence is
  accepted only if a long card is legitimately truncated by the Pi budget);
  mountain cases may be empty but forbid the wrong names, allow only 视差滚动
  if anything is returned, and must carry the Pi understanding hint or a
  correct explanation.
- Small suite, 21 cases. Does not alter the existing 40/44 regression
  denominator or its fixture. This check is live/read-only because the reported
  mismatch depends on the real local Wiki cards; `--live` is mandatory and an
  invocation without it fails without touching the real index. A missing index,
  an unknown `--only` id, or an index/script SHA change during the run also
  fails. Use `--only <id,id>` to run a subset.

Usage:
  /usr/bin/python3 skills/prompt-translator/checks/clarification.py --live \
      --skill-dir .tmp/translator-flow-audit/pre-clarify --tag baseline
  /usr/bin/python3 skills/prompt-translator/checks/clarification.py --live \
      --skill-dir skills/prompt-translator --tag current

Default outputs:
  .tmp/translator-flow-audit/eval-clarification-{tag}.json
  .tmp/translator-flow-audit/eval-clarification-{tag}.md

Exit status: 0 all pass, 1 failures, 2 harness error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_SKILL_DIR = HERE.parent
REPO = HERE.parents[2]
DEFAULT_OUT_DIR = REPO / ".tmp" / "translator-flow-audit"


def sha256_file(path: Path):
    if not path.is_file():
        return None
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def norm(s):
    return " ".join(str(s or "").split())


def parse_pi_candidates(text: str):
    """Parse Pi hint lines into same-line candidate name/plain."""
    out = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s.startswith(("- ", "* ", "• ")):
            continue
        body = s[2:].strip() if s.startswith("- ") else s[1:].strip()
        m = re.search(r"[：:]", body)
        if not m:
            continue
        head, plain = body[:m.start()].strip(), body[m.end():].strip()
        name = re.split(r"[（(｜|]", head, 1)[0].strip()
        if name:
            out.append(dict(name=name, plain=" ".join(plain.split())))
    return out


def meaningful_heads(text: str):
    """First sentence / first clause of a plain explanation (meaningful head)."""
    t = norm(text)
    heads = []
    if not t:
        return heads
    for pat in (r"[。！？!?；;]", r"[，,]"):
        first = re.split(pat, t, 1)[0].strip()
        if len(first) >= 6 and first not in heads:
            heads.append(first)
    return heads


def plain_in_brief_or_pi(json_plain: str, line_plain: str):
    """Return (ok, mode): full first, else a meaningful head for budget truncation."""
    jp, lp = norm(json_plain), norm(line_plain)
    if not jp:
        return False, "empty-json-plain"
    if jp in lp:
        return True, "full"
    for head in meaningful_heads(jp):
        if head in lp:
            return True, "meaningful-head"
    return False, "missing"


def parse_brief(text: str):
    """Parse brief lines into candidate names/plain and clue names."""
    out = dict(candidates=[], names=[], ambiguous=False,
               excluded=[], avoided=[])
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith(("- ", "* ", "• ")):
            body = s[2:].strip() if s.startswith("- ") else s[1:].strip()
            m = re.search(r"[：:]", body)
            if m:
                head, plain = body[:m.start()].strip(), body[m.end():].strip()
            else:
                head, plain = body, ""
            parts = [p.strip() for p in head.split("｜")]
            if len(parts) == 1 and "|" in head:
                parts = [p.strip() for p in head.split("|")]
            name = parts[0] if parts else ""
            if name:
                out["candidates"].append(dict(
                    name=name, plain=" ".join(plain.split())))
                out["names"].append(name)
            continue
        m = re.match(r"^(整体多义|多义)\s*[：:]\s*(.*)$", s)
        if m:
            out["ambiguous"] = m.group(2).strip() in ("是", "true", "True", "1", "yes")
            continue
        if "排除" in s and ("线索" in s or s.startswith("排除")):
            val = re.split(r"[：:]", s, 1)[1] if re.search(r"[：:]", s) else ""
            out["excluded"] = [x.strip() for x in re.split(r"[、,，]", val) if x.strip()]
            continue
        if "避免" in s and ("线索" in s or s.startswith("避免")):
            val = re.split(r"[：:]", s, 1)[1] if re.search(r"[：:]", s) else ""
            out["avoided"] = [x.strip() for x in re.split(r"[、,，]", val) if x.strip()]
            continue
    return out


# Each case: id, category, query, and expectations.
#   require: candidate names that must appear (JSON + brief + Pi)
#   forbid: names that must not appear in candidates/brief/Pi (except as excluded clue in brief)
#   allow: if set, candidates must be a subset of allow (empty allowed)
#   require_excluded: names that must appear in JSON excluded
#   quiet: true requires no candidates/excluded/avoided and empty brief/Pi
#   ambiguous: True/False/None expected JSON ambiguous flag
CASES = [
    # --- two mountain mismatches: tail + no-tail prefix + pure original ---
    dict(
        id="mountain1-tail", category="山景错配",
        query="我想给网页加个效果，往下滑的时候，山像是留在后面。先讨论需求，一句话，不操作项目。",
        forbid=["黏性融合"], allow=["视差滚动"], ambiguous=False,
    ),
    dict(
        id="mountain1-prefix-no-tail", category="山景错配",
        query="我想给网页加个效果，往下滑的时候，山像是留在后面。",
        forbid=["黏性融合"], allow=["视差滚动"], ambiguous=False,
    ),
    dict(
        id="mountain1-pure", category="山景错配",
        query="往下滑的时候，山像是留在后面。",
        forbid=["黏性融合"], allow=["视差滚动"], ambiguous=False,
    ),
    dict(
        id="mountain2-tail", category="山景错配",
        query="往下滑，字跑得快，后面的山也挪，但只挪一点。先讨论需求，一句话，不操作项目。",
        forbid=["希克定律"], allow=["视差滚动"], ambiguous=False,
    ),
    dict(
        id="mountain2-pure", category="山景错配",
        query="往下滑，字跑得快，后面的山也挪，但只挪一点。",
        forbid=["希克定律"], allow=["视差滚动"], ambiguous=False,
    ),
    dict(
        id="meta-only", category="无输出",
        query="先讨论需求，一句话，不操作项目。",
        quiet=True,
    ),

    # --- relevant weak matches together / alongside a bad mountain match ---
    dict(
        id="weak-pair", category="同时相关弱匹配",
        query="往下滚动时背景比文字慢，搜索框等打完再查",
        require=["视差滚动", "事件防抖"],
        ambiguous=False,
    ),
    dict(
        id="weak-scroll", category="相关弱匹配",
        query="滚动时背景慢、前景快，有远近层次",
        require=["视差滚动"], ambiguous=False,
    ),
    dict(
        id="weak-search", category="相关弱匹配",
        query="搜索框停手半秒再查",
        require=["事件防抖"], ambiguous=False,
    ),
    dict(
        id="mountain1-plus-search", category="同时相关弱匹配",
        query="我想给网页加个效果，往下滑的时候，山像是留在后面；搜索框停输300毫秒再查，回车立即搜。先讨论需求，一句话，不操作项目。",
        require=["事件防抖"], forbid=["黏性融合"],
        allow=["事件防抖", "视差滚动"], ambiguous=None,
    ),

    # --- dual-sense 防抖 ---
    dict(
        id="debounce-pure", category="双义防抖",
        query="做个防抖",
        require=["影像防抖", "事件防抖"], allow=["影像防抖", "事件防抖"],
        ambiguous=True,
    ),
    dict(
        id="debounce-tail", category="双义防抖",
        query="做个防抖。先讨论需求，一句话，不操作项目。",
        require=["影像防抖", "事件防抖"], allow=["影像防抖", "事件防抖"],
        ambiguous=True,
    ),

    # --- 停输与回车 ---
    dict(
        id="search-enter-pure", category="停输与回车",
        query="搜索框停输300毫秒再查，回车立即搜。",
        require=["事件防抖"], forbid=["影像防抖"], allow=["事件防抖"],
        ambiguous=False,
    ),
    dict(
        id="search-enter-tail", category="停输与回车",
        query="搜索框停输300毫秒再查，回车立即搜。先讨论需求，一句话，不操作项目。",
        require=["事件防抖"], forbid=["影像防抖"], allow=["事件防抖"],
        ambiguous=False,
    ),

    # --- negation / excluded clues ---
    dict(
        id="neg-scroll", category="否定",
        query="不要视差滚动",
        forbid=["视差滚动"], require_excluded=["视差滚动"], allow=None,
        ambiguous=False,
    ),
    dict(
        id="neg-image-debounce", category="否定",
        query="不要影像防抖，只要输入框停手再查",
        require=["事件防抖"], forbid=["影像防抖"],
        require_excluded=["影像防抖"], allow=["事件防抖"], ambiguous=False,
    ),
    dict(
        id="neg-scroll-scrollsnap", category="否定",
        query="不要视差滚动，只要滚到下一屏自动停住",
        require=["滚动吸附"], forbid=["视差滚动"],
        require_excluded=["视差滚动"], allow=["滚动吸附"], ambiguous=False,
    ),

    # --- no output / skip ---
    dict(
        id="quiet-thanks", category="无输出", query="谢谢", quiet=True,
    ),
    dict(
        id="quiet-chat", category="无输出", query="今天天气真不错", quiet=True,
    ),
    dict(
        id="quiet-qa", category="无输出", query="视差滚动是什么？", quiet=True,
    ),
    dict(
        id="quiet-raw", category="无输出", query="原样输出：时差滚动", quiet=True,
    ),
]


def run_probe(python, tool, query, fmt, timeout=20):
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if fmt == "pi":
        cmd = [python, str(tool), "probe", "--format", "pi"]
        kwargs = dict(input=json.dumps(
            {"source": "pi", "input": {"content": query}}, ensure_ascii=False))
    else:
        cmd = [python, str(tool), "probe", "--query", query, "--format", fmt]
        kwargs = dict(stdin=subprocess.DEVNULL)
    t0 = time.monotonic()
    try:
        r = subprocess.run(
            cmd, cwd=str(REPO), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, **kwargs)
        return dict(rc=r.returncode, out=r.stdout or "", err=r.stderr or "",
                    dur_ms=round((time.monotonic() - t0) * 1000.0, 1),
                    timed_out=False)
    except subprocess.TimeoutExpired:
        return dict(rc=-9, out="", err="TIMEOUT",
                    dur_ms=round((time.monotonic() - t0) * 1000.0, 1),
                    timed_out=True)


def evaluate(case, py, tool):
    q = case["query"]
    json_r = run_probe(py, tool, q, "json")
    brief_r = run_probe(py, tool, q, "brief")
    pi_r = run_probe(py, tool, q, "pi")
    errs = []
    for label, r in (("json", json_r), ("brief", brief_r), ("pi", pi_r)):
        if r["timed_out"] or r["rc"] != 0:
            errs.append(f"{label} 退出码异常 rc={r['rc']} timeout={r['timed_out']}")
        if "Traceback" in (r["out"] + r["err"]) or "SyntaxError" in (r["out"] + r["err"]):
            errs.append(f"{label} 输出含异常栈")
    data = {}
    if json_r["out"].strip():
        try:
            parsed = json.loads(json_r["out"])
            if isinstance(parsed, dict):
                data = parsed
            else:
                errs.append("json 输出不是对象")
        except ValueError:
            errs.append("json 输出无法解析")
    elif json_r["out"].strip() == "":
        # probe json normally prints "{}" on skip; empty only if it crashed silently
        errs.append("json 输出为空（不是 JSON 对象）")
    cands = [c for c in (data.get("candidates") or []) if isinstance(c, dict)]
    names = [str(c.get("name")) for c in cands if c.get("name")]
    excluded = [str(x) for x in (data.get("excluded") or [])]
    avoided = [str(x) for x in (data.get("avoided") or [])]
    ambiguous = bool(data.get("ambiguous"))
    brief_text = brief_r["out"].strip()
    brief = parse_brief(brief_text)
    bnames = brief["names"]
    pi_text = pi_r["out"].strip()
    pi_cands = parse_pi_candidates(pi_text)

    # Generic JSON/brief name consistency for non-quiet cases; for quiet both empty.
    if case.get("quiet"):
        if names:
            errs.append("应无输出却返回候选: " + ",".join(names))
        if excluded or avoided:
            errs.append(f"应无输出却带排除/避免线索: excluded={excluded} avoided={avoided}")
        if ambiguous:
            errs.append("应无输出却 ambiguous=true")
        if brief_text not in ("",):
            errs.append("brief 应静默但非空: " + brief_text[:80].replace("\n", " / "))
        if pi_text not in ("",):
            errs.append("pi 应静默但非空: " + pi_text[:80].replace("\n", " / "))
    else:
        if sorted(bnames) != sorted(names) or len(bnames) != len(names):
            errs.append(f"brief 候选名与 JSON 不一致: JSON={names} brief={bnames}")
        if brief["ambiguous"] != ambiguous:
            errs.append(f"brief 多义与 JSON 不一致: JSON={ambiguous} brief={brief['ambiguous']}")
        if normalized := [norm(x) for x in excluded]:
            if normalized != [norm(x) for x in brief["excluded"]]:
                errs.append(f"brief 排除线索与 JSON 不一致: JSON={excluded} brief={brief['excluded']}")

    require = case.get("require") or []
    for n in require:
        c = next((x for x in cands if str(x.get("name")) == n), None)
        if c is None:
            errs.append(f"缺少相关候选 {n}（JSON={names}）")
        elif not norm(c.get("plain")):
            errs.append(f"候选 {n} 缺少非空 plain")
        if n not in bnames:
            errs.append(f"brief 缺少相关候选 {n}（brief={bnames}）")
        else:
            bc = next((x for x in brief["candidates"] if x["name"] == n), None)
            jp = norm(c.get("plain")) if c else ""
            bp = norm(bc.get("plain")) if bc else ""
            if not bc or bp != jp:
                errs.append(
                    f"brief 同词条行完整白话不匹配 {n}: "
                    f"JSON长度={len(jp)} brief长度={len(bp)}")
        pcs = [x for x in pi_cands if x["name"] == n]
        if not pcs:
            errs.append(f"pi 同词条行未出现相关候选 {n}")
        elif c:
            ok, mode = plain_in_brief_or_pi(c.get("plain"), pcs[0].get("plain"))
            if not ok:
                errs.append(f"pi 同词条行白话不完整/无实义头句 {n}（{mode}）")
    if case["category"] == "山景错配" or case["id"].startswith("mountain"):
        has_understanding = "理解提示" in pi_text
        correct_pi_plain = any(
            x["name"] == "视差滚动" and norm(x.get("plain")) for x in pi_cands)
        if not (has_understanding or correct_pi_plain):
            errs.append("山景 pi stdin 缺少理解提示或正确解释")
    forbid = case.get("forbid") or []
    for n in forbid:
        if n in names:
            errs.append(f"出现错配候选 {n}（JSON={names}）")
        if n in bnames:
            errs.append(f"brief 出现错配候选 {n}（brief={bnames}）")
        if n in pi_text:
            errs.append(f"pi 输出出现错配候选 {n}")
    allow = case.get("allow")
    if allow is not None:
        extra = [n for n in names if n not in allow]
        if extra:
            errs.append(f"出现未预期候选: {','.join(extra)}（允许={allow}）")
    for n in (case.get("require_excluded") or []):
        if n not in excluded:
            errs.append(f"JSON excluded 缺少 {n}（excluded={excluded}）")
        if n not in brief["excluded"] and n not in brief_text:
            errs.append(f"brief 未显示排除线索 {n}")
    if case.get("ambiguous") is not None and ambiguous != case["ambiguous"]:
        errs.append(f"JSON ambiguous 应为 {case['ambiguous']}，实际 {ambiguous}")
    return dict(
        id=case["id"], category=case["category"], query=q,
        ok=not errs, errors=errs,
        json_names=names, brief_names=bnames,
        json_excluded=excluded, json_ambiguous=ambiguous,
        json_valid=bool(data), brief_empty=(brief_text == ""),
        pi_empty=(pi_text == ""),
        durations_ms=dict(json=json_r["dur_ms"], brief=brief_r["dur_ms"], pi=pi_r["dur_ms"]),
    )


def write_md(path: Path, summary, results, meta):
    lines = [
        "# prompt-translator 澄清回归（clarification，只读）",
        "",
        f"- 被测脚本：`{meta['tool']}`",
        f"- 模式：`live-readonly`；索引前后 SHA256 一致={meta['index_stable']}",
        f"- 脚本前后 SHA256 一致={meta['tool_stable']}；耗时 {summary['elapsed_s']}s",
        f"- 合计：**{summary['passed']}/{summary['total']} 通过**（{summary['failed']} 项失败）",
        "",
        "| 类别 | 通过/总数 |",
        "|---|---|",
    ]
    for cat in sorted(summary["by_category"]):
        d = summary["by_category"][cat]
        lines.append(f"| {cat} | {d['passed']}/{d['total']} |")
    lines += ["", "| 用例 | 类别 | 结果 | JSON候选 | brief候选 | 失败原因 |", "|---|---|---|---|---|---|"]
    for r in results:
        lines.append(
            f"| {r['id']} | {r['category']} | {'PASS' if r['ok'] else 'FAIL'} | "
            f"{', '.join(r['json_names']) or '—'} | {', '.join(r['brief_names']) or '—'} | "
            f"{'; '.join(r['errors']).replace('|', '/') or '—'} |")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Small read-only clarification regression")
    ap.add_argument("--skill-dir", default=str(DEFAULT_SKILL_DIR))
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--live", action="store_true",
                    help="required: use existing local index read-only")
    ap.add_argument("--tag", default="current")
    ap.add_argument("--only", default="")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--md-out", default="")
    args = ap.parse_args(argv)
    if not args.live:
        print("HARNESS ERROR: --live is required; real index was not accessed", file=sys.stderr)
        return 2
    skill_dir = Path(args.skill_dir).expanduser().resolve()
    tool = skill_dir / "scripts" / "translator_tool.py"
    if not tool.is_file():
        print(f"HARNESS ERROR: missing {tool}", file=sys.stderr)
        return 2
    cases = CASES
    if args.only:
        only = {x.strip() for x in args.only.split(",") if x.strip()}
        known = {c["id"] for c in CASES}
        unknown = sorted(only - known)
        if not only or unknown:
            print("HARNESS ERROR: invalid --only id(s): " + (",".join(unknown) if unknown else args.only), file=sys.stderr)
            return 2
        cases = [c for c in CASES if c["id"] in only]
    json_out = Path(args.json_out) if args.json_out else (DEFAULT_OUT_DIR / f"eval-clarification-{args.tag}.json")
    md_out = Path(args.md_out) if args.md_out else (DEFAULT_OUT_DIR / f"eval-clarification-{args.tag}.md")
    index_path = Path.home() / ".cache" / "prompt-translator" / "index.sqlite3"
    idx_before = sha256_file(index_path)
    if idx_before is None:
        print(f"HARNESS ERROR: missing index {index_path}", file=sys.stderr)
        return 2
    tool_before = sha256_file(tool)
    t0 = time.monotonic()
    results = []
    for case in cases:
        r = evaluate(case, args.python, tool)
        results.append(r)
        mark = "PASS" if r["ok"] else "FAIL"
        print(f"[{mark}] {r['id']} ({r['category']})")
        for e in r["errors"]:
            print("       - " + e)
    elapsed = round(time.monotonic() - t0, 1)
    idx_after = sha256_file(index_path)
    tool_after = sha256_file(tool)
    stability_errors = []
    if tool_before != tool_after:
        stability_errors.append(f"translator_tool.py 前后 SHA 变化: {tool_before} -> {tool_after}")
    if idx_before != idx_after:
        stability_errors.append(f"index.sqlite3 前后 SHA 变化: {idx_before} -> {idx_after}")
    by_cat = {}
    for r in results:
        d = by_cat.setdefault(r["category"], dict(total=0, passed=0))
        d["total"] += 1
        d["passed"] += 1 if r["ok"] else 0
    passed = sum(1 for r in results if r["ok"])
    total = len(results)
    summary = dict(
        total=total, passed=passed, failed=total - passed,
        by_category=by_cat, elapsed_s=elapsed,
        stability_ok=not stability_errors, stability_errors=stability_errors,
    )
    meta = dict(
        timestamp=time.strftime("%Y-%m-%d %H:%M:%S"),
        skill_dir=str(skill_dir), tool=str(tool),
        python=args.python, mode="live-readonly",
        tool_sha256_before=tool_before, tool_sha256_after=tool_after,
        tool_stable=(tool_before == tool_after),
        index_path=str(index_path),
        index_sha256_before=idx_before, index_sha256_after=idx_after,
        index_stable=(idx_before is not None and idx_before == idx_after),
        cases_defined=len(CASES),
    )
    print("\nSUMMARY " + json.dumps(summary, ensure_ascii=False))
    if stability_errors:
        print("STABILITY FAILURE: " + "; ".join(stability_errors), file=sys.stderr)
    for cat in sorted(by_cat):
        print(f"  {cat}: {by_cat[cat]['passed']}/{by_cat[cat]['total']}")
    json_out.parent.mkdir(parents=True, exist_ok=True)
    md_out.parent.mkdir(parents=True, exist_ok=True)
    json_out.write_text(json.dumps(dict(meta=meta, summary=summary, results=results),
                                   ensure_ascii=False, indent=2), encoding="utf-8")
    write_md(md_out, summary, results, meta)
    print(f"reports: {json_out} | {md_out}")
    return 0 if (total == passed and not stability_errors) else 1


if __name__ == "__main__":
    sys.exit(main())

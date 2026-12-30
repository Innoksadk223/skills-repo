#!/usr/bin/env python3
"""Independent offline source-gate and JSON ambiguity checks.

This check is separate from the frozen 40/44 flow regression and the
cross-domain/blind case sets. It reuses only regression.py's synthetic Wiki
fixture in a temporary HOME, never the user's real Wiki or cache.

Covered:
  1. stdin host source gate matrix (top-level source=pi accepted; missing
     source / input.source=pi / cron / system / bad JSON / chitchat / verbatim
     skipped; alma without threadId returns {}).
  2. Generic `probe --query ... --format json` ambiguity assertion: at least
     two candidates, ambiguous=true, and at least two pairwise-distinguishable
     non-empty plain explanations.

Reports contain only assertion booleans, candidate names, byte counts and
generic failure labels. They intentionally do not copy card explanations,
raw probe output, or any knowledge-base text into stdout/report files.

Usage:
  python3 skills/prompt-translator/checks/source_gate.py
  python3 skills/prompt-translator/checks/source_gate.py \
      --skill-dir .tmp/translator-flow-audit/baseline/skills/prompt-translator
  python3 skills/prompt-translator/checks/source_gate.py \
      --json-out .tmp/translator-flow-audit/eval-source-gate.json \
      --md-out .tmp/translator-flow-audit/eval-source-gate.md
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_SKILL_DIR = HERE.parent
sys.path.insert(0, str(HERE))
import regression as R  # noqa: E402


QUERY = "搜索框停手半秒再查"
EXPECTED_CANDIDATE = "事件防抖"
VERBATIM = "原样输出：防抖"
AMBIG_QUERY = "做个防抖"


def _fixture_plain(name: str) -> str:
    for card in R.FIXTURE_CARDS:
        if card.get("name") == name:
            return str(card.get("plain_explain") or card.get("definition") or "")
    return ""


def _stdout_bytes(text: str) -> int:
    return len((text or "").encode("utf-8"))


def _base_result(cid, group, label, fmt, expected):
    return dict(id=cid, group=group, label=label, fmt=fmt, expected=expected,
                rc=None, stdout_bytes=0, ok=False, errors=[])


def _run_stdin(runner, cid, group, label, payload_text, fmt="pi", expected="empty"):
    rec = _base_result(cid, group, label, fmt, expected)
    r = runner.probe(None, fmt, stdin_text=payload_text)
    out = r["out"] if isinstance(r.get("out"), str) else ""
    err = r.get("err", "")
    rec["rc"] = r.get("rc")
    rec["stdout_bytes"] = _stdout_bytes(out)
    errs = rec["errors"]
    if rec["rc"] != 0:
        errs.append("退出码非 0")
    if "Traceback" in out or "Traceback" in err or "SyntaxError" in out or "SyntaxError" in err:
        errs.append("输出含异常栈")
    if expected == "nonempty_plain":
        if rec["stdout_bytes"] <= 0 or not out.strip():
            errs.append("有效顶层 pi 输入未产生提示块")
        else:
            plain = _fixture_plain(EXPECTED_CANDIDATE)
            if not plain or plain not in out:
                errs.append("有效顶层 pi 输入缺少完整白话释义")
            if "<wiki_term_hints>" not in out:
                errs.append("有效顶层 pi 输入缺少提示块标签")
    elif expected == "{}":
        if out.strip() != "{}":
            errs.append("alma 缺 threadId 应返回 {}")
        elif rec["stdout_bytes"] != 3:
            errs.append("alma 缺 threadId 的 {} 字节数不为 3")
    else:  # empty
        if rec["stdout_bytes"] != 0 or out.strip() != "":
            errs.append("应跳过/静默但 stdout 非空")
    rec["ok"] = not errs
    return rec


def _run_json_ambiguity(runner, cid="json-amb-01"):
    rec = dict(id=cid, group="json_ambiguity", label="probe --query --format json 歧义两条 plain 可区分",
               fmt="json", expected=">=2 candidates; ambiguous=true; >=2 pairwise-distinct non-empty plain",
               rc=None, json_ok=False, candidate_count=0, candidate_names=[],
               ambiguous=False, plain_nonempty_count=0, plain_pairwise_distinct=False,
               ok=False, errors=[])
    r = runner.probe(AMBIG_QUERY, "json")
    out = r["out"] if isinstance(r.get("out"), str) else ""
    err = r.get("err", "")
    rec["rc"] = r.get("rc")
    errs = rec["errors"]
    if rec["rc"] != 0:
        errs.append("退出码非 0")
    if "Traceback" in out or "Traceback" in err or "SyntaxError" in out or "SyntaxError" in err:
        errs.append("输出含异常栈")
    try:
        data = json.loads(out) if out.strip() else {}
        rec["json_ok"] = isinstance(data, dict)
    except ValueError:
        data = {}
        errs.append("JSON 输出无法解析")
    cands = data.get("candidates") if isinstance(data, dict) else None
    cands = [c for c in cands if isinstance(c, dict)] if isinstance(cands, list) else []
    names = [str(c.get("name")) for c in cands if c.get("name")]
    plains = [str(c.get("plain", "")).strip() for c in cands]
    nonempty = [p for p in plains if p]
    # Pairwise distinguishable: none empty, not identical, no one is contained in another.
    pairwise = (
        len(nonempty) >= 2
        and len(set(nonempty)) == len(nonempty)
        and all(
            (a != b and a not in b and b not in a)
            for i, a in enumerate(nonempty)
            for b in nonempty[i + 1:]
        )
    )
    rec["candidate_count"] = len(cands)
    rec["candidate_names"] = names
    rec["ambiguous"] = bool(data.get("ambiguous")) if isinstance(data, dict) else False
    rec["plain_nonempty_count"] = len(nonempty)
    rec["plain_pairwise_distinct"] = pairwise
    if not rec["json_ok"]:
        pass
    else:
        if len(cands) < 2:
            errs.append("候选少于 2 条")
        if not rec["ambiguous"]:
            errs.append("ambiguous 不为 true")
        if len(nonempty) < 2:
            errs.append("有白话释义的候选少于 2 条")
        elif not pairwise:
            errs.append("两条 plain 释义不能清晰区分")
        if len(set(names)) != len(names):
            errs.append("候选名称重复")
    rec["ok"] = not errs
    return rec


def build_cases(runner):
    results = []
    # Reproduce #99 point 2: --format pi (except alma note).
    valid_payload = json.dumps({"source": "pi", "input": {"content": QUERY}}, ensure_ascii=False)
    results.append(_run_stdin(
        runner, "src-01", "source_gate", "顶层 pi + 有效内容", valid_payload,
        fmt="pi", expected="nonempty_plain"))
    results.append(_run_stdin(
        runner, "src-02", "source_gate", "缺 source", json.dumps(
            {"input": {"content": QUERY}}, ensure_ascii=False), fmt="pi", expected="empty"))
    results.append(_run_stdin(
        runner, "src-03", "source_gate", "input.source=pi", json.dumps(
            {"input": {"source": "pi", "content": QUERY}}, ensure_ascii=False),
        fmt="pi", expected="empty"))
    results.append(_run_stdin(
        runner, "src-04", "source_gate", "isCron 顶层", json.dumps(
            {"source": "pi", "isCron": True, "input": {"content": QUERY}}, ensure_ascii=False),
        fmt="pi", expected="empty"))
    results.append(_run_stdin(
        runner, "src-05", "source_gate", "isCron input 内", json.dumps(
            {"source": "pi", "input": {"content": QUERY, "isCron": True}}, ensure_ascii=False),
        fmt="pi", expected="empty"))
    results.append(_run_stdin(
        runner, "src-06", "source_gate", "系统文本 SYSTEM:", json.dumps(
            {"source": "pi", "input": {"content": "SYSTEM: " + QUERY}}, ensure_ascii=False),
        fmt="pi", expected="empty"))
    results.append(_run_stdin(
        runner, "src-07", "source_gate", "坏 JSON stdin", "not json",
        fmt="pi", expected="empty"))
    results.append(_run_stdin(
        runner, "src-08", "source_gate", "闲聊：谢谢", json.dumps(
            {"source": "pi", "input": {"content": "谢谢"}}, ensure_ascii=False),
        fmt="pi", expected="empty"))
    results.append(_run_stdin(
        runner, "src-09", "source_gate", "原样输出：防抖", json.dumps(
            {"source": "pi", "input": {"content": VERBATIM}}, ensure_ascii=False),
        fmt="pi", expected="empty"))
    results.append(_run_stdin(
        runner, "src-10", "source_gate", "alma 缺 threadId → {}", json.dumps(
            {"input": {"content": QUERY}}, ensure_ascii=False),
        fmt="alma", expected="{}"))
    results.append(_run_json_ambiguity(runner))
    return results


def write_reports(results, summary, json_out, md_out):
    if json_out:
        p = Path(json_out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(dict(summary=summary, results=results), ensure_ascii=False,
                                indent=2), encoding="utf-8")
    if md_out:
        p = Path(md_out)
        p.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# 独立来源闸门与 JSON 歧义检查（离线夹具）",
            "",
            f"- 被测脚本：`{summary['tool']}`",
            "- 方式：复用 regression.py 合成 Wiki 夹具 + 临时 HOME；不读真实 Wiki/索引。",
            "- 报告只含断言布尔、候选名与字节数，不复制卡片白话或原始输出。",
            f"- 合计：**{summary['passed']}/{summary['total']} 通过**（{summary['failed']} 失败）",
            "",
            "| 用例 | 分组 | 项目 | 结果 | stdout 字节 | 断言摘要 |",
            "|---|---|---|---|---|---|",
        ]
        for r in results:
            if r["group"] == "json_ambiguity":
                metrics = (f"candidates={r['candidate_count']}；names={r['candidate_names']}；"
                           f"ambiguous={r['ambiguous']}；plain_nonempty={r['plain_nonempty_count']}；"
                           f"plain_pairwise_distinct={r['plain_pairwise_distinct']}")
            else:
                metrics = (f"fmt={r['fmt']}；rc={r['rc']}；stdout_bytes={r['stdout_bytes']}；"
                           f"expect={r['expected']}")
            reason = "; ".join(r["errors"]) if r["errors"] else "ok"
            lines.append(f"| {r['id']} | {r['group']} | {r['label']} | "
                         f"{'PASS' if r['ok'] else 'FAIL'} | {r.get('stdout_bytes', '')} | "
                         f"{metrics}；{reason} |")
        lines.append("")
        p.write_text("\n".join(lines), encoding="utf-8")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Independent offline source-gate and JSON ambiguity checks")
    ap.add_argument("--skill-dir", default=str(DEFAULT_SKILL_DIR),
                    help="skill directory containing scripts/translator_tool.py")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--md-out", default="")
    args = ap.parse_args(argv)
    skill_dir = Path(args.skill_dir).expanduser().resolve()
    runner = None
    try:
        runner = R.Runner(skill_dir, live=False)
        results = build_cases(runner)
    except Exception as exc:
        print(f"HARNESS ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        if runner is not None:
            runner.close()
    passed = sum(1 for r in results if r["ok"])
    total = len(results)
    summary = dict(tool=str(skill_dir / "scripts" / "translator_tool.py"),
                   mode="fixture-offline", total=total, passed=passed,
                   failed=total - passed)
    print(json.dumps(summary, ensure_ascii=False))
    for r in results:
        print(f"[{'PASS' if r['ok'] else 'FAIL'}] {r['id']} {r['label']}")
        for e in r["errors"]:
            print("       - " + e)
    write_reports(results, summary, args.json_out, args.md_out)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

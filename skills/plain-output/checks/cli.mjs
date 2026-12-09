#!/usr/bin/env node
// 用法：
//   node cli.mjs <文件...>            人读输出，error 级别返回退出码 1
//   node cli.mjs --json <文件...>     机器读输出（盲测用）
//   cat x.md | node cli.mjs -          从 stdin 读

import { readFileSync } from 'node:fs';
import { lintText, lineOf, summarize } from './checks.mjs';

const argv = process.argv.slice(2);
const json = argv.includes('--json');
const paths = argv.filter((a) => !a.startsWith('--'));

if (paths.length === 0) {
  console.error('用法: node cli.mjs [--json] <文件... | ->');
  process.exit(2);
}

const results = [];
for (const p of paths) {
  const text = p === '-' ? readFileSync(0, 'utf8') : readFileSync(p, 'utf8');
  const findings = lintText(text).map((f) => ({ ...f, line: lineOf(text, f.index), file: p }));
  results.push({ file: p, findings });
}

if (json) {
  console.log(JSON.stringify(results, null, 2));
} else {
  let errors = 0;
  for (const r of results) {
    if (r.findings.length === 0) {
      console.log(`${r.file}: 0 命中`);
      continue;
    }
    for (const f of r.findings) {
      if (f.severity === 'error') errors++;
      console.log(`${f.file}:${f.line}  [${f.severity}] ${f.zh} (${f.rule}) — ${f.message}`);
      console.log(`    ${f.excerpt}`);
    }
  }
  const total = results.flatMap((r) => r.findings);
  const s = summarize(total);
  const counts = {};
  for (const f of total) counts[f.rule] = (counts[f.rule] ?? 0) + 1;
  console.log(`\n合计 ${s.error} error / ${s.warn} warn`);
  if (Object.keys(counts).length) console.log('按规则: ' + Object.entries(counts).map(([k, v]) => `${k}=${v}`).join(' '));
  if (errors > 0) process.exit(1);
}

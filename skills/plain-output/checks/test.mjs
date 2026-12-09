// 每条规则两组用例：错例必须命中，对例必须零命中。
// 跑法：node --test test.mjs

import test from 'node:test';
import assert from 'node:assert/strict';
import { lintText, RULES } from './checks.mjs';

const CASES = [
  {
    rule: 'degree-stack',
    bad: '这个方法极其高效、无比方便。',
    good: '这个方法将任务耗时从 10 分钟缩短到 5 分钟。',
  },
  {
    rule: 'strawman',
    bad: '这不是简单的流程微调，而是办事体验的彻底重塑。',
    good: '原本要跑三个窗口的手续，现在一个窗口就能办完。',
  },
  {
    rule: 'filler-summary',
    bad: '总之，前面说的那些都指向同一件事。',
    good: '下午两点后一般不到 5 分钟。',
  },
  {
    rule: 'noun-verb',
    bad: '我们对本月的采购流程进行了一次系统性的简化调整。',
    good: '本月采购审批从四道签字减到两道。',
  },
  {
    rule: 'defensive',
    bad: '需要说明的是，这并不意味着线下培训毫无价值，也不能一概而论。',
    good: '这一结论来自上季度的两期试点，还没在全公司铺开。',
  },
  {
    rule: 'vague-stack',
    bad: '某些情况下，线上录播可能在一定程度上节省成本。',
    good: '百人以上的通识课改用线上录播，人均成本能降六成。',
  },
  {
    rule: 'one-thing',
    bad: '方案成本低，但交付周期长，不过风险可控。',
    good: '周末上午入场排队通常超过 30 分钟。场馆人流翻倍是一个原因。',
  },
  {
    rule: 'short-format',
    bad: '# 小标题\n- 第一点\n- 第二点\n',
    good: '排队通常超过 30 分钟。人流翻倍是一个原因。',
  },
];

for (const c of CASES) {
  test(`${c.rule}: 错例命中`, () => {
    const ids = lintText(c.bad).map((f) => f.rule);
    assert.ok(ids.includes(c.rule), `期望命中 ${c.rule}，实际 ${JSON.stringify(ids)}`);
  });

  test(`${c.rule}: 对例零命中`, () => {
    const ids = lintText(c.good).map((f) => f.rule);
    assert.ok(!ids.includes(c.rule), `期望不命中 ${c.rule}，实际 ${JSON.stringify(ids)}`);
  });
}

const CLEAN = [
  '周末上午入场排队通常超过 30 分钟。场馆人流翻倍是一个原因。',
  '临时入口还要人工核验门票，也拖慢了速度。下午两点后一般不到 5 分钟。',
].join('');

test('整段合规文本零命中', () => {
  const findings = lintText(CLEAN);
  assert.deepEqual(
    findings.map((f) => f.rule),
    [],
    `合规文本不该有命中，实际 ${JSON.stringify(findings)}`,
  );
});

test('整段问题文本至少命中 5 条不同规则', () => {
  const BAD = [
    '# 问题文本\n- 第一条\n- 第二条\n',
    '总之，这不是一次简单的调整，而是极其高效、无比方便的改写。',
    '我们对本月的采购流程进行了一次系统性的简化调整。',
    '需要说明的是，这并不意味着旧流程毫无价值，也不能一概而论。',
    '某些情况下，新流程可能在一定程度上节省成本，但上线周期长，不过风险可控。',
  ].join('\n');
  const ids = new Set(lintText(BAD).map((f) => f.rule));
  assert.ok(ids.size >= 5, `期望 ≥5 条规则命中，实际 ${ids.size}: ${[...ids]}`);
});

test('规则表 8 条且 id 唯一', () => {
  assert.equal(RULES.length, 8);
  assert.equal(new Set(RULES.map((r) => r.id)).size, 8);
});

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
    rule: 'long-paragraph',
    bad: '云盘会在后台把短时间内的多次修改合并成一批，等系统空闲、电量充足且网络稳定时再统一上传，这样可以减少耗电和重复流量，但刚改完的几分钟里另一台设备看不到变化，如果电脑刚合盖休眠、切了热点、开了低数据模式，或者代理把同步域名绕到了不稳定线路上，这一批上传就会被一直往后推。',
    good: '查了 424 篇笔记，找到 6 处断链、3 组重复，已全部修完。\n\n- **断链（6 处）**：已改成现标题并补别名。\n- **重复（3 组）**：已合并并留备份。',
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
    '总之，这不是一次简单的调整，而是极其高效、无比方便的改写。',
    '我们对本月的采购流程进行了一次系统性的简化调整。',
    '需要说明的是，这并不意味着旧流程毫无价值，也不能一概而论。',
    '某些情况下，新流程可能在一定程度上节省成本，但上线周期长，不过风险可控。',
    '云盘会在后台把短时间内的多次修改合并成一批，等系统空闲、电量充足且网络稳定时再统一上传，这样可以减少耗电和重复流量，但刚改完的几分钟里另一台设备看不到变化，如果电脑刚合盖休眠、切了热点、开了低数据模式，或者代理把同步域名绕到了不稳定线路上，这一批上传就会被一直往后推。',
  ].join('\n\n');
  const ids = new Set(lintText(BAD).map((f) => f.rule));
  assert.ok(ids.size >= 5, `期望 ≥5 条规则命中，实际 ${ids.size}: ${[...ids]}`);
});

test('long-paragraph 跳过代码块与表格', () => {
  const SAMPLE = [
    '```txt',
    '这是一段放在代码块里很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长的原始日志。',
    '```',
    '',
    '| 列一 | 列二 |',
    '|---|---|',
    '| 这是一段放在表格里的说明文字，即便整张表格加起来字数很多也不会被当成密密麻麻的正文长段落处理，而是按行独立扫读，方便快速定位关键字段和对应数值，不会触发超长正文段落提醒。 | 正常 |',
  ].join('\n');
  const hits = lintText(SAMPLE).filter((f) => f.rule === 'long-paragraph');
  assert.deepEqual(hits, []);
});

test('规则表 8 条且 id 唯一', () => {
  assert.equal(RULES.length, 8);
  assert.equal(new Set(RULES.map((r) => r.id)).size, 8);
});

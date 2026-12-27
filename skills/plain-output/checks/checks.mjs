// plain-output 规则的机械形式：一条规则一个检测函数。
// 返回结构统一为 { rule, zh, severity, message, index, excerpt }。
// severity: error = 明确违规；warn = 需人看上下文（合法用法存在）。

const SENTENCE_BREAK = /[。！？；\n]/;

/** 把文本切成句子，保留每句在原文中的起始位置。 */
export function splitSentences(text) {
  const out = [];
  let start = 0;
  for (let i = 0; i < text.length; i++) {
    if (SENTENCE_BREAK.test(text[i])) {
      const raw = text.slice(start, i);
      if (raw.trim()) out.push({ text: raw, index: start });
      start = i + 1;
    }
  }
  const tail = text.slice(start);
  if (tail.trim()) out.push({ text: tail, index: start });
  return out;
}

/** 行号 = 该位置之前换行符个数 + 1。 */
export function lineOf(text, index) {
  let line = 1;
  for (let i = 0; i < index && i < text.length; i++) if (text[i] === '\n') line++;
  return line;
}

function hits(text, re, rule, zh, severity, message) {
  const found = [];
  re.lastIndex = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    found.push({
      rule,
      zh,
      severity,
      message,
      index: m.index,
      excerpt: m[0].slice(0, 40),
    });
    if (m.index === re.lastIndex) re.lastIndex++;
  }
  return found;
}

/** 逐句计数式检测：句子中出现 count 个以上候选词即报。 */
function countInSentences(text, words, threshold, rule, zh, severity, message) {
  const found = [];
  for (const s of splitSentences(text)) {
    let n = 0;
    for (const w of words) n += s.text.split(w).length - 1;
    if (n >= threshold) {
      found.push({ rule, zh, severity, message, index: s.index, excerpt: s.text.trim().slice(0, 40) });
    }
  }
  return found;
}

const DEGREE = ['极其', '无比', '异常', '极为', '十分', '格外', '绝顶'];
const VAGUE = ['可能', '也许', '或许', '大致', '某种程度上', '一定程度上', '某种意义上'];
const CONTRAST = ['但', '但是', '不过', '然而', '而且', '并且', '同时', '另外'];

export const RULES = [
  {
    id: 'degree-stack',
    zh: '不堆程度词',
    severity: 'error',
    detect(text) {
      return [
        ...hits(
          text,
          /(极其|无比|异常|极为|十分|格外|绝顶)[^，。；！？\n]{0,10}(极其|无比|异常|极为|十分|格外|绝顶)/g,
          'degree-stack',
          '不堆程度词',
          'error',
          '同一从句里叠了两个程度词',
        ),
        ...hits(
          text,
          /(非常|特别|十分|格外|相当|极其|无比)(高效|方便|重要|强大|优秀|出色|完美|理想|好用|漂亮)/g,
          'degree-stack',
          '不堆程度词',
          'error',
          '程度词加评价形容词，未给事实',
        ),
        ...countInSentences(text, DEGREE, 2, 'degree-stack', '不堆程度词', 'error', '同一句出现两个以上程度词'),
      ];
    },
  },
  {
    id: 'strawman',
    zh: '不立靶造势',
    severity: 'warn',
    detect(text) {
      return [
        ...hits(text, /不是[^。！？\n]{1,30}而是/g, 'strawman', '不立靶造势', 'warn', '「不是……而是……」句式'),
        ...hits(text, /这分明是|难道不是|与其说是[^。\n]{0,20}不如说是/g, 'strawman', '不立靶造势', 'warn', '反问或拔高式造势'),
      ];
    },
  },
  {
    id: 'filler-summary',
    zh: '不注水重复',
    severity: 'warn',
    detect(text) {
      return hits(
        text,
        /^[ \t]*(总之|综上所述|总而言之|归根结底|总的来说)[，,]/gm,
        'filler-summary',
        '不注水重复',
        'warn',
        '段首总结词，后文多为复述',
      );
    },
  },
  {
    id: 'noun-verb',
    zh: '动作写成动词',
    severity: 'error',
    detect(text) {
      return [
        ...hits(text, /进行了?[一二两几]?次|进行(了)?[^。\n]{0,8}(调整|修改|优化|检查|处理|分析)/g, 'noun-verb', '动作写成动词', 'error', '动词藏进名词，「进行……」'),
        ...hits(text, /做出[^。\n]{0,6}(修改|调整|决定|回应)|对于[^。\n]{0,8}而言|对[^。\n]{0,10}进行/g, 'noun-verb', '动作写成动词', 'error', '「对于……而言」「对……进行」，名词化结构'),
      ];
    },
  },
  {
    id: 'defensive',
    zh: '不写防御性铺垫',
    severity: 'error',
    detect(text) {
      return [
        ...hits(
          text,
          /并不是否认|无意贬低|仍需理性看待|不能一概而论|并非否定|这并不是说/g,
          'defensive',
          '不写防御性铺垫',
          'error',
          '免责或自我辩护句式',
        ),
        ...hits(text, /需要说明的是|当然[，,]?\s*这(并)?不意味着|这不意味着/g, 'defensive', '不写防御性铺垫', 'warn', '预设读者会误解的铺垫'),
      ];
    },
  },
  {
    id: 'vague-stack',
    zh: '不堆模糊限定',
    severity: 'warn',
    detect(text) {
      return countInSentences(text, VAGUE, 2, 'vague-stack', '不堆模糊限定', 'warn', '同一句叠了两个以上模糊限定');
    },
  },
  {
    id: 'one-thing',
    zh: '一句说一件事',
    severity: 'warn',
    detect(text) {
      return countInSentences(text, CONTRAST, 2, 'one-thing', '一句说一件事', 'warn', '一句里两处转折或并列');
    },
  },
  {
    id: 'long-paragraph',
    zh: '短段分层',
    severity: 'warn',
    detect(text) {
      const found = [];
      const lines = text.split('\n');
      let inFence = false;
      let offset = 0;
      let paraStart = -1;
      let paraLines = [];

      const flush = () => {
        if (paraLines.length === 0) return;
        const body = paraLines.join('');
        const chars = body.replace(/\s+/g, '').length;
        if (chars > 120) {
          found.push({
            rule: 'long-paragraph',
            zh: '短段分层',
            severity: 'warn',
            message: `单段 ${chars} 字（超过 120 字），建议拆短或改短列表`,
            index: paraStart,
            excerpt: body.trim().slice(0, 40),
          });
        }
        paraStart = -1;
        paraLines = [];
      };

      for (const line of lines) {
        const trimmed = line.trim();
        if (/^(```|~~~)/.test(trimmed)) {
          flush();
          inFence = !inFence;
        } else if (inFence) {
          // 跳过代码块
        } else if (
          !trimmed ||
          /^#{1,6}\s/.test(trimmed) ||
          /^(?:[-*+]|\d+\.)\s/.test(trimmed) ||
          /^\|/.test(trimmed) ||
          /^([-*_])\1{2,}$/.test(trimmed)
        ) {
          flush();
        } else {
          if (paraStart === -1) paraStart = offset;
          paraLines.push(trimmed);
        }
        offset += line.length + 1;
      }
      flush();
      return found;
    },
  },
];

/** 跑全部规则，按位置排序。 */
export function lintText(text) {
  const all = [];
  for (const rule of RULES) all.push(...rule.detect(text));
  return all.sort((a, b) => a.index - b.index || a.rule.localeCompare(b.rule));
}

export function summarize(findings) {
  const by = { error: 0, warn: 0 };
  for (const f of findings) by[f.severity]++;
  return by;
}

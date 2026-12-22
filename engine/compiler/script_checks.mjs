// 写稿自查（分镜校验的一部分，纯静态、几毫秒）：写稿时最容易漏、又能交给程序的几条。
// 出处：E02 做了 13 版，v6 以后理解度测试每一轮都找出一处新的「靠猜」，几乎都是这几类——
// 新词没当场讲清（「不背规则」没看过上一集的人不懂）、例子里的数没交代从哪来（「咳嗽两声…1乘2」的 2 是不是咳了两次）、
// 画面上写的和旁白说的不是一回事、开场的小故事没回收、留给下一集的不是一个清楚的问题。
// 讲法本身好不好程序判断不了：这里只查「写没写、在不在、隔了多远」，默认只给建议（风格规范 gates 的 script.*），私有配置可以升成 hard。
// 字段（都写在分镜里）：
//   brief.terms：[{ term, explain, kind?: 'example', bridge?, prev?: true }]——这一集的新词、新例子、接着上一集用的词，
//                explain 是旁白里讲清它的那半句，bridge（新例子）是把它和前面熟悉的例子接上的那半句；
//   facts[].from（kind: example 的示意数值）：{ "4": "天黑最要紧，给它4", … }——每个数在旁白里交代它从哪来的那半句；
//   brief.payoff（可选）：片中回收开场小故事的那半句，回收句和开场没有共用三个字以上时写。
// 另有三条不用写字段：回描是不是重复（script.retrace），配音风险（script.tts）：很短的问句，和含有以前被听错过的字的句子（tts/misheard.json），
// 别家的名字（script.names）：片子里念到、写到别的内容平台、应用、AI 产品的名字。名单在 style.names.words（私有配置里配，不配不查）。
// 儿化（script.erhua）：旁白里的「哪儿」「一点儿」配不出来。
import fs from 'node:fs';
import { strip } from './validate.mjs';

const CN = { 零: 0, 〇: 0, 一: 1, 二: 2, 两: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9 };
const UNIT = { 十: 10, 百: 100, 千: 1000 };
// 一串汉字数字可能是哪些数：没有十百千万亿的按一个个念（一九五八 → 1958，也算出现过 1、9、5、8），有的按数值念（一千七百五十亿 → 1750、175000000000）
function cnValues(run) {
  const out = new Set();
  if (![...run].some((c) => UNIT[c] || c === '万' || c === '亿')) {
    out.add([...run].map((c) => CN[c]).join(''));
    for (const c of run) out.add(String(CN[c]));
    return out;
  }
  let total = 0, sec = 0, num = 0;
  for (const c of run) {
    if (CN[c] !== undefined) num = CN[c];
    else if (UNIT[c]) { sec += (num || 1) * UNIT[c]; num = 0; }
    else { sec += num; out.add(String(sec)); total += sec * (c === '万' ? 1e4 : 1e8); sec = 0; num = 0; }
  }
  sec += num;
  if (sec) out.add(String(sec));
  out.add(String(total + sec));
  return out;
}
// 一段旁白里说到了哪些数（阿拉伯数字和汉字念法都算：年份和多位数在旁白稿里写念法）
export function saidNumbers(text) {
  const s = new Set(text.match(/\d+(?:\.\d+)?/g) ?? []);
  for (const run of text.match(/[零〇一二两三四五六七八九十百千万亿]+/g) ?? []) for (const v of cnValues(run)) s.add(v);
  return s;
}
// 动作里会画到画面上的字（text、label、各种标签数组）；位置、颜色、引用这些不算
const NOT_DRAWN = new Set(['id', 'type', 'at', 'on', 'after', 'target', 'color', 'anchor', 'note', 'layout', 'bleed', 'ahead', 'kind', 'speed', 'lead', 'hold', 'src', 'ep', 'copyOf', 'shift', 'grid', 'is']); // src、ep：贴图的文件名和它代表哪一集；copyOf：复用件写的是原元素的 id；shift：平移量；grid：表格名（t1、g00 这类）；is：这一笔画的是什么（scene.change 认东西用）——都不是写在画面上的字
const drawnStrings = (a) => Object.entries(a).filter(([k]) => !NOT_DRAWN.has(k)).flatMap(([, v]) => (typeof v === 'string' ? [v] : Array.isArray(v) ? v.flat(3).filter((x) => typeof x === 'string') : []));

// 预告里的这些词不算「这一集没讲过的东西」：问法、代词、连词
const STOP = new Set(['下一集', '下集', '下一期', '我们', '你们', '他们', '它们', '大家', '怎么', '怎样', '如何', '知道', '为什么', '什么', '可是', '但是', '那么', '这个', '那个', '哪个', '哪些', '哪边', '哪里', '哪儿', '多少', '是不是', '能不能', '会不会', '到底', '究竟', '一下', '试试', '一试', '自己', '还是', '就是', '这样', '那样', '如果', '要是', '真的', '还能', '能够', '可以', '应该', '一起', '接下来', '然后']);
const SEG = typeof Intl !== 'undefined' && Intl.Segmenter ? new Intl.Segmenter('zh', { granularity: 'word' }) : null;
const contentWords = (t) => (SEG ? [...SEG.segment(t)].filter((g) => g.isWordLike).map((g) => g.segment) : t.match(/[一-鿿]{2,}/g) ?? []).filter((w) => /^[一-鿿]{2,}$/.test(w) && !STOP.has(w));
// 两段文字有没有共用的一串汉字（≥ n 个字）
const shares = (a, b, n) => { for (let i = 0; i + n <= a.length; i++) { const s = a.slice(i, i + n); if (/^[一-鿿]+$/.test(s) && b.includes(s)) return s; } return null; };

export function scriptIssues(beats, style) {
  const issues = [], add = (gate, where, msg) => issues.push({ gate, where, msg }), err = (where, msg) => issues.push({ gate: null, where, msg });
  const script = beats.narration?.script ?? '';
  const sents = script.match(/[^。？！]+[。？！]?/g) ?? [];
  const sentOf = (frag) => { const f = strip(frag); return f ? sents.findIndex((s) => strip(s).includes(f)) : -1; };
  const brief = beats.brief ?? {}, episode = beats.kind === 'episode';
  const W = style.narrative?.[beats.kind]?.termWithin ?? 3;
  const quote = (k) => `第 ${k + 1} 句「${sents[k].slice(0, 14)}${sents[k].length > 14 ? '…' : ''}」`;

  // 1. 新词、新例子、接着上一集用的词：当场讲清（第一次说到它的那句，往后 W 句以内）
  const terms = brief.terms;
  if (terms !== undefined && !Array.isArray(terms)) err('brief.terms', '要写成数组：[{ term, explain }, …]');
  else if (episode && script && !terms?.length) add('script.terms', 'brief.terms', '没写：列出这一集的新词、新例子，和接着上一集用的词，各写上旁白里讲清它的那半句（explain）。写出来就看得出哪个没讲（E02 v6：「不背规则」，没看过上一集的人不知道规则是什么）');
  (Array.isArray(terms) ? terms : []).forEach((t, i) => {
    const T = `brief.terms[${i}]「${t.term ?? ''}」`;
    if (!t.term || !t.explain) return err(T, '要写 term（词）和 explain（旁白里讲清它的那半句）');
    const s0 = sents.findIndex((s) => s.includes(t.term));
    if (s0 < 0) return err(T, '旁白稿里没有这个词');
    const se = sentOf(t.explain);
    if (se < 0) return err(`${T}.explain`, `「${t.explain}」不在旁白稿里`);
    if (se - s0 > W) add('script.terms', T, `第一次说到在${quote(s0)}，讲清它的「${t.explain}」在第 ${se + 1} 句，隔了 ${se - s0} 句（要求 ${W} 句以内）：新词当场讲清，别让观众带着疑问往下听`);
    if (t.kind === 'example') {
      if (!t.bridge) add('script.terms', T, '是新例子，没写 bridge：换到陌生的例子前，先接上前面熟悉的那个，说清新例子里的东西各是什么（E02 v5 从灯一下跳到打孔卡片，用户：很多人理解不过来）；写上旁白里接上的那半句');
      else {
        const sb = sentOf(t.bridge);
        if (sb < 0) err(`${T}.bridge`, `「${t.bridge}」不在旁白稿里`);
        else if (Math.abs(sb - s0) > W) add('script.terms', T, `新例子第一次说到在${quote(s0)}，接上熟悉例子的「${t.bridge}」在第 ${sb + 1} 句，隔了 ${Math.abs(sb - s0)} 句（要求 ${W} 句以内）`);
      }
    }
  });
  const ep = beats.series?.episode ?? 1;
  if (episode && beats.series?.serial && ep > 1 && Array.isArray(terms) && terms.length && !terms.some((t) => t.prev))
    add('script.terms', 'brief.terms', `剧集第 ${ep} 集，没有一个标 prev: true 的词：上一集讲过、这一集要用的（上一集的结论、说好的那样东西），也列进来，写上这一集里重新交代它的那半句——没看过上一集的人也要看得懂`);

  // 2. 数：画面上写的数，旁白要在这句或前面说到；示意数值要交代从哪来
  const said = new Set();
  (beats.phrases ?? []).forEach((p, pi) => {
    for (const v of saidNumbers(`${p.text ?? ''}|${p.caption ?? ''}`)) said.add(v);
    for (const a of p.actions ?? []) for (const s of drawnStrings(a)) for (const n of s.match(/\d+(?:\.\d+)?/g) ?? [])
      if (!said.has(n)) add('script.numbers', `phrases[${pi}].${a.id}`, `画面上写「${s}」，其中的 ${n} 旁白到这句（「${(p.caption ?? p.text ?? '').slice(0, 14)}」）还没说到：画面上的数，旁白要在这句或前面说出来，不然观众不知道它是哪来的`);
  });
  const examples = (beats.facts ?? []).map((f, i) => [f, i]).filter(([f]) => f.kind === 'example');
  for (const [f, i] of examples) {
    const nums = (f.match ?? []).filter((x) => /^\d+(?:\.\d+)?$/.test(x));
    if (!nums.length) continue;
    if (!f.from) { if (episode) add('script.numbers', `facts[${i}]`, `示意数值 ${nums.join('、')} 没写 from：每个数写上旁白里交代它从哪来的那半句（{ "4": "天黑最要紧，给它4" }）。E02 的测试者猜过「咳嗽两声…1乘2」的 2 是不是咳了两次、跺三脚算一次还是三次`); continue; }
    if (typeof f.from !== 'object' || Array.isArray(f.from)) { err(`facts[${i}].from`, '要写成 { "数": "旁白里交代它从哪来的那半句" }'); continue; }
    const miss = nums.filter((n) => !f.from[n]);
    if (miss.length) add('script.numbers', `facts[${i}].from`, `${miss.join('、')} 没写从哪来`);
    for (const [n, frag] of Object.entries(f.from)) {
      const sf = sentOf(frag);
      if (sf < 0) { err(`facts[${i}].from.${n}`, `「${frag}」不在旁白稿里`); continue; }
      const first = sents.findIndex((s) => (s.match(/\d+(?:\.\d+)?/g) ?? []).includes(n));
      if (first >= 0 && first < sf) add('script.numbers', `facts[${i}].from.${n}`, `${n} 在${quote(first)}就用上了，交代它从哪来的「${frag}」在第 ${sf + 1} 句：先交代来历，再拿它算`);
    }
  }

  // 3. 开场的小故事，片中要回收（E02 v4：开场「跺了三脚还是黑的」，片子没再回到它；v5 回收成「天黑的权重定小了」）
  const P = beats.phrases ?? [];
  const hooks = P.map((p, i) => [p, i]).filter(([p]) => p.role === 'hook');
  if (episode && hooks.length) {
    const lastHook = hooks.at(-1)[1];
    // 回收要在开场那一节之后（没分节就在前四分之一之后）
    const nextCh = P.findIndex((p, i) => i > lastHook && p.chapter);
    const from = nextCh > 0 ? nextCh : Math.max(lastHook + 1, Math.ceil(P.length / 4));
    const hookText = strip(hooks.map(([p]) => p.text).join(''));
    const later = P.slice(from);
    if (brief.payoff) {
      if (!later.some((p) => strip(p.text).includes(strip(brief.payoff)))) add('script.payoff', 'brief.payoff', `「${brief.payoff}」不在开场那一节之后的旁白里`);
    } else if (!later.some((p) => shares(hookText, strip(p.text), 3)))
      add('script.payoff', `phrases[${hooks[0][1]}]`, `开场的小故事（「${hookText.slice(0, 16)}…」）在后面没再提到：片中按这一集讲的道理回收一次，把开场的问题答上（E02 v4）。回收的句子和开场没有共用三个字以上时，把它写进 brief.payoff`);
  }

  // 4. 留给下一集的：说成一个问题，问的是这一集讲过的东西（悬念，不是一头雾水）
  const nexts = P.map((p, i) => [p, i]).filter(([p]) => p.role === 'next');
  if (episode && nexts.length && sents.length) {
    const idx = [...new Set(nexts.map(([p]) => sentOf(p.text)).filter((k) => k >= 0))];
    const qs = idx.filter((k) => /[？?]$/.test(sents[k]) || nexts.some(([p]) => sentOf(p.text) === k && /[？?]$/.test(p.caption ?? '')));
    if (!qs.length) add('script.next', `phrases[${nexts[0][1]}]`, '留给下一集的没有说成一个问题：片尾用一句具体的问题点出来（「可是猜错了，它怎么知道该拧哪个旋钮？」），让观众知道这里还有个问题，而不是觉得刚才没看懂');
    for (const k of qs) {
      const before = sents.slice(0, k).join('');
      const unknown = [...new Set(contentWords(sents[k]).filter((w) => !before.includes(w)))];
      if (unknown.length) add('script.next', `phrases[${nexts.find(([p]) => sentOf(p.text) === k)?.[1] ?? nexts[0][1]}]`, `预告的问题里「${unknown.join('」「')}」前面没讲过：留给下一集的问题，用这一集讲过的东西来问（只把「怎么做到」留下）`);
    }
  }
  // 5. 配音容易出错的句子（E03：内容定稿后每轮退回都是配音问题，两句爸爸的短问句被听错）：写稿时就提醒，改说法或定稿前单听这几句
  const SHORT_Q = style.tts?.shortQuestionMax ?? 5;
  sents.forEach((s, k) => {
    const n = strip(s).length;
    if (/[？?]$/.test(s.trim()) && n <= SHORT_Q) add('script.tts', `narration.script ${quote(k)}`, `只有 ${n} 个字的问句：配音容易念含糊、句末掉下去，回转识别也容易听错（E03「那，拧哪个？」听成「那您哪个」）。把问的东西说全（「那该拧哪一个旋钮？」），或者定稿前单听这一句`);
  });
  // 5a. 别家平台、产品的名字（script.names）：有的内容平台把「第三方平台名称、代号、LOGO、水印」
  //     算违规风险，可能限流。发布前才发现就得重配音、重渲染，所以写稿时就拦。
  //     查观众看得到、听得到的全部文字：旁白稿、每句旁白和字幕、画面上的字、章节名、片尾卡（附言，和 facts 里会列上去的 cite）
  const names = nameFinder(style.names?.words);
  if (names) {
    const see = (where, t) => { const hit = names(t); if (hit.length) add('script.names', where, `有别家平台或产品的名字「${hit.join('」「')}」（${String(t).trim().slice(0, 24)}）：平台可能当第三方标识限流。换成说得清的泛称（「一个真的 AI 模型」「一家短视频平台」），出处记在 facts.source，不上画面`); };
    // 旁白稿里可以有不属于任何一句分镜的话（compile.mjs 按顺序往后找），配音照念：整篇都查，分镜里已经点名的不重复报
    const inPhrases = new Set((beats.phrases ?? []).flatMap((p) => names(p.text)));
    sents.forEach((s, k) => { if (names(s).some((w) => !inPhrases.has(w))) see(`narration.script ${quote(k)}`, s); });
    Object.entries(beats.narration?.voices ?? {}).forEach(([k, v]) => see(`narration.voices.${k}.label`, v?.label)); // 对话字幕开口时带的称呼
    (beats.phrases ?? []).forEach((p, i) => {
      see(`phrases[${i}].text`, p.text);
      if (names(p.caption).join() !== names(p.text).join()) see(`phrases[${i}].caption`, p.caption);
      see(`phrases[${i}].chapter`, typeof p.chapter === 'string' ? p.chapter : p.chapter?.title);
      (p.actions ?? []).forEach((a) => see(`phrases[${i}] 画面「${a.id ?? a.type}」`, drawnStrings(a).join(' ')));
    });
    if (beats.endCard !== false) {
      see('endCard', [beats.endCard?.title, ...[beats.endCard?.lines ?? []].flat()].filter(Boolean).join(' '));
      (beats.facts ?? []).forEach((f, i) => { if (f.media === undefined) see(`facts[${i}].cite（会列在片尾卡上）`, [f.cite].flat().filter(Boolean).join(' ')); });
    }
  }

  // 5b. 儿化（script.erhua）：配音把「儿」吞掉或拖成一个字，回转识别写成没有「儿」的说法，换多少种子都对不上
  //     （E04 精配两句各试满 30 个种子；E08 成片精配「乘到哪儿，就写在哪儿」两句又各试满 30 个，主讲配音多跑了一个多小时）。
  //     「儿」自己是一个音节的词（儿子、女儿、婴儿……）不算
  sents.forEach((s, k) => {
    const er = [...new Set([...strip(s).replace(ER_WORDS, (m) => '＿'.repeat(m.length)).matchAll(/[一-鿿]儿/g)].map((m) => m[0]))];
    if (er.length) add('script.erhua', `narration.script ${quote(k)}`, `「${er.join('」「')}」是儿化：配音会把「儿」吞掉，回转识别对不上，种子换满也配不出。写成不带「儿」的说法（${er.map((w) => `「${ER_FIX[w] ?? w[0]}」`).join('、')}）`);
    // 稿子里没写「儿」，配音自己加：问地方的「从哪、在哪、去哪、到哪、往哪」和「哪来、哪去」，后面不跟「里」，配音常念成「哪儿」，
    // 回转识别也写成「哪儿」，和稿子对不上（e04-elnino 样片「不然热从哪冒出来？」快配 8 条全念成「从哪儿冒出来」，拆成两半也没过）。
    // 只查问地方的这几种：「哪个、哪几步、哪层」这类问「哪一个」的不会念成「哪儿」（PR #90 审查：只看后一个字，量词、数词列不全）
    const na = [...new Set([...s.matchAll(/(.?)哪(.?)/g)].filter((m) => (NA_PLACE.test(m[1]) || /[来去]/.test(m[2])) && !NA_OK.test(m[2])).map((m) => `${m[1]}哪`))];
    if (na.length) add('script.erhua', `narration.script ${quote(k)}`, `「${na.join('」「')}」后面没有「里」：配音常念成「哪儿」，回转识别对不上（e04-elnino「从哪冒出来」8 条全念成「从哪儿」）。写成「${na.map((w) => `${w}里`).join('」「')}」`);
  });
  const byNeedle = new Map();
  for (const p of misheard()) for (const w of (p.risky?.length ? p.risky : [strip(p.said ?? '')]).filter(Boolean)) {
    const hit = sents.map((s, k) => [s, k]).filter(([s]) => strip(s).includes(w)).map(([, k]) => k);
    if (hit.length && !byNeedle.has(w)) byNeedle.set(w, [p, hit]);
  }
  for (const [w, [p, hit]] of byNeedle)
    add('script.tts', 'narration.script', `「${w}」以前被听错过（「${p.said}」听成「${p.heard}」${p.from ? `，${p.from}` : ''}），这一集 ${hit.length} 句有它：${hit.slice(0, 4).map(quote).join('、')}${hit.length > 4 ? ' 等' : ''}。能换说法就换，换不了的定稿前单听`);
  // 6. 回描（script.retrace）：只在两种地方值得——指回镜头外、前面画过的旧东西（换了节、回看），或者顿悟那一步把要总结的东西描一遍。
  //    别的回描是重复：东西刚画完、就在画面里，再描一遍只是让笔多动一下，还拖慢画面（E03 样片 28 句里 36 处回描，用户：太多了）。
  //    镜头在一节里框着这一节画过的全部（computePhraseCam），所以「同一节画的」就算在画面里。时间按旁白字数估（每秒 retraceRate 字）
  {
    const R = style.narrative?.retrace ?? {}, RECENT = R.recentSec ?? 8, RATE = R.rate ?? 4;
    const drawnAt = new Map(), chapterOf = [];
    let ch = 0;
    beats.phrases.forEach((p, i) => {
      if ((p.chapter || p.block) && i) ch++;
      chapterOf[i] = ch;
      for (const a of p.actions ?? []) if (a.type !== 'retrace' && !drawnAt.has(a.id)) drawnAt.set(a.id, i);
    });
    const chars = beats.phrases.map((p) => strip(p.text ?? '').length);
    let n = 0, flagged = 0;
    beats.phrases.forEach((p, i) => {
      for (const a of (p.actions ?? []).filter((x) => x.type === 'retrace')) {
        n++;
        const j = drawnAt.get(a.target);
        if (j === undefined) continue;
        // 从目标画下的那个词（它的 at）念到回描的那个词，按字数估秒数
        const tj = beats.phrases[j], aj = (tj.actions ?? []).find((x) => x.id === a.target), tx = strip(tj.text ?? '');
        const rest = j < i ? tx.length - Math.max(0, tx.indexOf(strip(aj?.at ?? ''))) : 0;
        const upto = Math.max(0, strip(p.text ?? '').indexOf(strip(a.at ?? '')));
        const sec = (rest + chars.slice(j + 1, i).reduce((x, y) => x + y, 0) + (j < i ? upto : 0)) / RATE;
        const recent = sec < RECENT, inView = chapterOf[j] === chapterOf[i] && !(p.revisit ?? []).length;
        if (!recent && (!inView || p.role === 'aha')) continue;
        flagged++;
        add('script.retrace', `phrases[${i}].${a.id}`, `回描「${a.target}」（「${(p.caption ?? p.text ?? '').slice(0, 12)}」）：` + (recent ? `它${j === i ? '就是这句画的' : `约 ${Math.floor(sec)} 秒前刚画`}` : '它是这一节画的，正在画面里') +
          (p.role === 'aha' ? '：顿悟句也一样，刚画完的东西观众还看着，推近把它框进来就够了，不用再描' : '，再描一遍只是重复。回描只用在两处：指回镜头外、前面画过的旧东西（换了节或回看），或顿悟那一步（role: aha）描出前面画的、要总结的东西。别的删掉，让笔停一下、镜头静一会儿就好'));
      }
    });
    if (flagged > 3) add('script.retrace', 'phrases', `这一集 ${n} 处回描，${flagged} 处是重复（上面逐条列了）`);
  }
  // 7. 父子对话（script.dad，有爸爸的句子才查）：爸爸是捧哏，替观众问、往歪处带、复述要点。
  //    孩子连说太多句没有爸爸（E07 样片 v6 第 5–9 节连说 15 句、31 句，用户：父亲都没怎么「捧哏」）；
  //    爸爸的句子老用同一个开头（E04 v2 爸爸 26 句里 13 句「合着」开头，用户：感觉不好）
  if (P.some((p) => p.speaker === 'dad')) {
    const N = style.narrative?.[beats.kind]?.dadEvery ?? style.narrative?.episode?.dadEvery ?? 12;
    const OPEN = style.narrative?.[beats.kind]?.dadOpenerMax ?? style.narrative?.episode?.dadOpenerMax ?? 2;
    // 片尾的全景长镜头（camera: overview）不算孩子在讲解，把连说断开
    const kid = (i) => P[i].speaker !== 'dad' && P[i].camera !== 'overview';
    for (let i = 0; i < P.length; ) {
      if (!kid(i)) { i++; continue; }
      let j = i;
      while (j + 1 < P.length && kid(j + 1)) j++;
      if (j - i + 1 > N) add('script.dad', `phrases[${i}]–[${j}]`, `孩子连说 ${j - i + 1} 句没有爸爸（「${strip(P[i].text).slice(0, 10)}」到「${strip(P[j].text).slice(0, 10)}」，上限 ${N} 句）：中间插一两句爸爸——替观众问出「那它怎么……」、往观众真会想歪的地方带、或者复述刚才那一步`);
      i = j + 1;
    }
    // 只数口头禅式的开头；「那它怎么……」这种接话问句正是要爸爸说的（上面那条就这么建议），「我」「一」这种句子本身的开头也不算
    const FILLER = ['合着', '那可不', '敢情', '好家伙', '这么说'];
    const opener = (t) => FILLER.find((w) => strip(t ?? '').startsWith(w)) ?? '';
    const byOpen = new Map();
    P.forEach((p, i) => { if (p.speaker === 'dad') { const w = opener(p.text); if (w) byOpen.set(w, [...(byOpen.get(w) ?? []), i]); } });
    for (const [w, idx] of byOpen) if (idx.length > OPEN)
      add('script.dad', `phrases[${idx.join(',')}]`, `爸爸 ${idx.length} 句都以「${w}」开头（上限 ${OPEN} 次）：开头换着用，多数句子不垫话直接说，口头禅留给真正的点睛处（E04「合着」13 次）；「那它怎么……」这类接话问句不算`);
  }
  return issues;
}

// 名单 → 查一段文字里有哪几个。字母的名字不分大小写、要是完整的一个词（Qwen3 算，「Kimio」不算「Kimi」）；中文照原样找
export function nameFinder(list) {
  const words = [list ?? []].flat().map((w) => String(w).trim()).filter(Boolean); // 名单写错格式（一个字符串、空串、数字）也不崩、不乱报
  if (!words.length) return null;
  const re = words.map((w) => [w, /^[\x20-\x7e]+$/.test(w) ? new RegExp(`(?<![A-Za-z])${w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(?![A-Za-z])`, 'i') : null]);
  return (t) => (t ? re.filter(([w, r]) => (r ? r.test(String(t)) : String(t).includes(w))).map(([w]) => w) : []);
}

// 「儿」自己念一个音节的词，不是儿化
const ER_WORDS = /儿[子童女歌时科孙媳戏化郎]|(?:新生|混血|[女婴幼孤胎少宠健小育托患弃产])儿/g; // 「孩儿」「男儿」不收：「小孩儿」「男孩儿」是儿化
const ER_FIX = { 哪儿: '哪里', 这儿: '这里', 那儿: '那里' }; // 别的去掉「儿」就行（一点儿 → 一点）
// 问地方的「哪」前面常跟的字（从哪、在哪、去哪、到哪、往哪、向哪、朝哪）；后面跟这些就不会念成「哪儿」：哪里、哪边、哪个、哪一……，「哪儿」本身由上面的儿化查
const NA_PLACE = /[从在去到往向朝]/;
const NA_OK = /[里边个些一几两儿面头方]/;

// 以前被听错过的说法：仓库里的 tts/misheard.example.json 加上本机私有的 tts/misheard.json（配音试满都没过时 qwen_clone.py 自动追加）。
// TTS_MISHEARD 只读指定的那个文件（自测用）
function misheard() {
  const files = process.env.TTS_MISHEARD ? [process.env.TTS_MISHEARD] : ['../../tts/misheard.example.json', '../../tts/misheard.json'].map((r) => new URL(r, import.meta.url));
  return files.filter((f) => fs.existsSync(f)).flatMap((f) => { try { return JSON.parse(fs.readFileSync(f, 'utf8')).pairs ?? []; } catch { return []; } });
}

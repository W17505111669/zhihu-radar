/**
 * V12 硬核参数正则保真度校验（零依赖，只需 node）。
 *
 *   node scripts/check_param_regex.js
 *
 * 为什么需要它：参数徽章对外承诺「逐字取自原文，未做任何改写」。
 * 这条承诺 pytest 查不到——正则在 webapp/pages.js 里，后端测试碰不到它。
 * 而它真的错过两次（都是拿真实语料跑出来的，不是假想）：
 *   ① 边界只排除字母数字，没排除小数点 → 「暗箱 0.5lux」被切成「5lux」，照度差 10 倍；
 *   ② 没允许负号 → 「-25℃ 低温续航」被切成「25℃」，低温测试变常温。
 * 两者都仍是原文的「子串」，所以只查子串关系查不出来，必须查**匹配起点是否落在数字中间**。
 *
 * 本脚本直接从 webapp/pages.js 抠出真正上线的那段正则源码来跑，不复制一份正则自欺欺人。
 */
const fs = require("fs");
const path = require("path");

const ROOT = path.resolve(__dirname, "..");
const src = fs.readFileSync(path.join(ROOT, "webapp", "pages.js"), "utf8");

// 抠出真实源码：const RP_NUM = ...; const RP_PARAM_RX = new RegExp(..., "g");
const start = src.indexOf("const RP_NUM");
const endMarker = '"g");';
const end = src.indexOf(endMarker, start);
if (start < 0 || end < 0) {
  console.error("✗ 在 webapp/pages.js 里找不到 RP_NUM / RP_PARAM_RX 定义");
  process.exit(1);
}
const snippet = src.slice(start, end + endMarker.length);
const RX = new Function(snippet + "\nreturn RP_PARAM_RX;")();
if (String(RX).includes("(?<")) {
  console.error("✗ 正则含后行断言，老 Safari 会在解析期抛错");
  process.exit(1);
}

// 与 paramChips 完全一致的上屏归一化
const norm = (s) => s.replace(/\s+/g, " ").trim();
function chips(text) {
  RX.lastIndex = 0;
  const out = [];
  let m;
  while ((m = RX.exec(text)) !== null) out.push({ chip: norm(m[1]), at: m.index + m[0].indexOf(m[1]) });
  return out;
}

let fail = 0;
const bad = (msg) => { console.error("✗ " + msg); fail++; };

// ---- 1. 定点回归：曾经真实出错的四类 ----
const CASES = [
  ["暗箱 0.5lux 照度下实拍", "0.5lux"],
  ["环境温度 -25℃ 连续飞行", "-25℃"],
  ["一分钟素材 1.5GB", "1.5GB"],
  ["导出后变成 59.2fps 的平均帧率", "59.2fps"],
  ["固件 v2.3.0 逆光炸机", "v2.3.0"],
  ["4K60 全像素读出", "4K60"],
  ["ISO 3200 起噪", "ISO 3200"],
  ["电池一直在 -10℃ 环境", "-10℃"],
];
for (const [text, want] of CASES) {
  const got = chips(text).map((c) => c.chip);
  if (!got.includes(want)) bad(`定点回归失败：${JSON.stringify(text)} 期望含 ${JSON.stringify(want)}，实得 ${JSON.stringify(got)}`);
}

// ---- 2. 全语料保真度：子串 + 起点不落在数字/负号中间 ----
// **三份都扫**：seed_corpus 是虚构兜底档案，real_corpus 是评委看到的真实长文，
// real_hot 是热榜广场的 150 条观点摘要——它们同样在提及明细页渲染参数徽章
// （routers 的提及明细跨空间：品牌长文来自 zhihu_search，热榜观点来自 question_answers）。
// 从前只扫前两份，旁白却说「正文里的参数徽章逐枚校验过」，热榜那 150 条恰好没被覆盖：
// 数字不假但覆盖面被措辞放大了。现在校验范围与承诺一致。
// 地板必须**按份给**：长文语料基线 1420/1945 枚，热榜摘要是短文本、基线只有个位数，
// 用同一个 500 枚地板去卡它，要么误报塌方、要么把它排除在闸门外——后者正是从前的做法。
const CORPORA = { "seed_corpus.json": 500, "real_corpus.json": 500, "real_hot.json": 3 };
let total = 0, midNumber = 0, notSubstring = 0;
const samples = [];
const perCorpus = [];
let textCount = 0;
for (const [name, floor] of Object.entries(CORPORA)) {
  const data = JSON.parse(fs.readFileSync(path.join(ROOT, "backend", "saas", name), "utf8"));
  const texts = [];
  (function walk(o) {
    if (Array.isArray(o)) return o.forEach(walk);
    if (o && typeof o === "object") {
      for (const [k, v] of Object.entries(o)) {
        if (k === "content" && typeof v === "string") texts.push(v);
        else walk(v);
      }
    }
  })(data);
  // 反空转地板：文件缺失 / 结构改名都会让这里静默变成 0 条，闸门看着绿其实什么都没校验
  if (!texts.length) bad(`${name} 未抽到任何 content 正文，该份校验已失明`);
  let mine = 0;
  for (const t of texts) {
    for (const { chip, at } of chips(t)) {
      mine++; total++;
      if (!t.includes(chip)) {
        notSubstring++;
        if (samples.length < 5) samples.push(["非子串", chip, t.slice(Math.max(0, at - 10), at + 14)]);
      }
      const prev = at > 0 ? t[at - 1] : "";
      if (prev && /[0-9.\-−]/.test(prev)) {
        midNumber++;
        if (samples.length < 5) samples.push(["数字中间起匹配", chip, t.slice(Math.max(0, at - 10), at + 14)]);
      }
    }
  }
  // 地板不能只判 0：命中 1 枚也能过「非空」，闸门照样空转。按份给地板，见上方注释。
  if (mine < floor) bad(`${name} 只命中 ${mine} 枚参数（该份地板 ${floor}），该份校验已塌方`);
  textCount += texts.length;
  perCorpus.push(`${name} ${texts.length} 条/${mine} 枚`);
}
if (notSubstring) bad(`${notSubstring} 枚徽章不是原文子串`);
if (midNumber) bad(`${midNumber} 枚徽章从小数/负数中间起匹配（量级或正负号被改写）`);
for (const [kind, chip, ctx] of samples) console.error(`   ${kind}: ${JSON.stringify(chip)} ← ${JSON.stringify(ctx)}`);

// ---- 3. 覆盖面不能因为收紧边界而塌掉 ----
if (total < 1000) bad(`全语料只命中 ${total} 枚参数，覆盖面异常偏低（基线约 2000+）`);

console.log(`语料 ${textCount} 条正文 · 命中参数 ${total} 枚 · 非子串 ${notSubstring} · 数字中间起匹配 ${midNumber}`);
console.log(`   分份：${perCorpus.join(" · ")}`);
if (fail) { console.error(`✗ ${fail} 项断言未通过`); process.exit(1); }
console.log("✓ 硬核参数正则保真度全部通过（定点回归 8 例 + 全语料逐枚校验）");
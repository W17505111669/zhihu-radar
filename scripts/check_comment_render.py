"""评论区渲染改动的逻辑级核验（无浏览器）：从 webapp/pages.js 原样抽出
commentEl / commentsBlock / commentsHot 三个函数，配最小 DOM 垫片在 Node 里跑断言。

核验两点：
  1. 评论缺 author 时不再显示「@知乎用户」，而是「作者未返回」；
  2. 全部评论都没有赞同数时，commentsHot 退回 commentsBlock，
     页面不出现「Top 高赞」「按赞同降序」这类无据口径。
用真实语料里的真实评论做输入，不用编造样例。
"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys

sys.stdout.reconfigure(encoding="utf-8")
ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = (ROOT / "webapp" / "pages.js").read_text(encoding="utf-8")


def grab(name: str) -> str:
    i = SRC.index("function " + name + "(")
    j = SRC.index("{", i)
    depth, k = 0, j
    while True:
        if SRC[k] == "{":
            depth += 1
        elif SRC[k] == "}":
            depth -= 1
            if depth == 0:
                break
        k += 1
    return SRC[i:k + 1]


HELPERS = """
const E = (t, c, x) => { const e = document.createElement(t); if (c) e.className = c; if (x != null) e.textContent = x; return e; };
const RP_HEAD = 5;
const rpStr = v => String(v == null ? "" : v);
const rpNum = n => { const v = Number(n); return isFinite(v) && v > 0 ? Math.floor(v) : 0; };
const rpSep = n => Number(n).toLocaleString("zh-CN");
function excerpt(t, n) { const s = rpStr(t).replace(/\\s+/g, " ").trim(); return s.length > n ? s.slice(0, n) + "…" : s; }
const RP_KIND = {
  official: ["官方回复", "k-official"], oppose: ["反对", "k-oppose"], question: ["追问", "k-question"],
  joke: ["玩梗", "k-joke"], folded: ["已折叠", "k-folded"], support: ["认同", "k-support"],
};
"""

DOM = """
class El {
  constructor(tag){ this.tag=tag; this.className=""; this._text=""; this.childNodes=[]; this.style={};
    this.classList={ _s:new Set(),
      add:(c)=>this.classList._s.add(c), remove:(c)=>this.classList._s.delete(c),
      toggle:(c,f)=>{ const on = f===undefined ? !this.classList._s.has(c) : !!f;
        on?this.classList._s.add(c):this.classList._s.delete(c); return on; },
      contains:(c)=>this.classList._s.has(c) }; }
  set textContent(v){ this._text=String(v); this.childNodes=[]; }
  get textContent(){ return this._text + this.childNodes.map(c=>c.textContent).join(""); }
  append(...cs){ cs.forEach(c=>this.childNodes.push(c)); }
  setAttribute(){}
  get outerText(){ return this.textContent; }
}
global.document = { createElement: t => new El(t) };
"""

corpus = json.loads((ROOT / "backend" / "saas" / "real_corpus.json").read_text(encoding="utf-8"))
real = [e for b in corpus["spaces"].values() for e in b["entries"] if e.get("comments")]
sample = real[0]
payload = json.dumps({"comments": sample["comments"], "comment_count": sample.get("comment_count", 0),
                      "title": sample.get("title", "")}, ensure_ascii=False)

js = DOM + HELPERS + "\n".join(grab(n) for n in ("commentEl", "commentsBlock", "commentsHot")) + """
const DATA = """ + payload + """;
const fails = [];
const ok = (cond, msg) => { if (!cond) fails.push(msg); };

// 1) 真实评论（只有 content）
const hot = commentsHot(DATA.comments, DATA.comment_count);
const txt = hot ? hot.textContent : "";
ok(hot !== null, "真实评论应渲染出评论区块，实得 null");
ok(!/知乎用户/.test(txt), "不得出现编造的统一作者「知乎用户」");
ok(/作者未返回/.test(txt), "缺作者应标「作者未返回」");
ok(!/Top 高赞/.test(txt), "无赞同数时不得声称 Top 高赞");
ok(!/按赞同降序/.test(txt), "无赞同数时不得声称按赞同降序");
ok(/评论 /.test(txt), "应退回普通评论区的「评论 N 条」口径");
ok(DATA.comments.every(c => txt.includes(c.content.slice(0, 12))), "每条评论正文都应如实出现");

// 2) 有赞同数时仍走热议版（不回归）
const withUp = DATA.comments.map((c, i) => ({ ...c, author: "真实作者" + i, upvotes: 10 + i, kind: "oppose" }));
const hot2 = commentsHot(withUp, DATA.comment_count);
const txt2 = hot2.textContent;
ok(/Top 高赞/.test(txt2), "有赞同数时应保留热议版");
ok(/@真实作者0/.test(txt2), "有作者时应显示真实作者");
ok(!/作者未返回/.test(txt2), "有作者时不应出现未返回标记");
const first = hot2.childNodes.find(c => c.className && c.className.includes("rp-cms-list"));
ok(first && first.childNodes[0].textContent.includes("@" + "真实作者" + (withUp.length - 1)),
   "热议版应按赞同降序，最高赞在首条");

// 3) 空列表
ok(commentsHot([], 0) === null, "空评论应返回 null");
ok(commentsHot([{content: "   "}], 3) === null, "全空白评论应返回 null");

console.log(JSON.stringify({
  sample_title: DATA.title, sample_comments: DATA.comments.length,
  declared: DATA.comment_count, rendered_head: txt.slice(0, 90), fails
}, null, 1));
process.exit(fails.length ? 1 : 0);
"""
tmp = ROOT / "data" / "_comment_render_check.js"
tmp.write_text(js, encoding="utf-8")
r = subprocess.run(["node", str(tmp)], capture_output=True, text=True, encoding="utf-8")
print(r.stdout or r.stderr)
print("exit", r.returncode)
sys.exit(r.returncode)
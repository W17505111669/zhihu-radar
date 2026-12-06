"""把真实评论正文回填进 real_corpus.json —— 只填接口真给了的字段。

知乎 CommentInfoList 的字段实测**只有 Content**（16548 条评论、0 个 author/upvotes/kind），
所以这里只写 {"content": ...}，绝不补作者、赞同、立场标签。
前端配套：commentEl 缺作者时标「作者未返回」；commentsHot 在无任何赞同时退回普通评论区，
不再声称「Top 高赞 / 按赞同降序」。

幂等：按 external_id 匹配，重复跑结果一致。
用法：python scripts/enrich_real_comments.py [每帖最多评论数，默认 30]
"""
from __future__ import annotations

import json
import pathlib
import re
import sys

sys.stdout.reconfigure(encoding="utf-8")
ROOT = pathlib.Path(__file__).resolve().parents[1]
CORPUS = ROOT / "backend" / "saas" / "real_corpus.json"
CAP = int(sys.argv[1]) if len(sys.argv) > 1 else 30
_EM = re.compile(r"</?em>")
SRCS = ("real_harvest_20261205.jsonl", "real_global_zhihu.jsonl", "real_expand_zhihu.jsonl",
        "real_burn_zhihu.jsonl", "real_burn_global.jsonl", "real_corpus_merged.jsonl")


def main():
    if not CORPUS.exists():
        raise SystemExit("real_corpus.json 不存在")
    doc = json.loads(CORPUS.read_text(encoding="utf-8"))
    cmap: dict[str, list[str]] = {}
    for name in SRCS:
        p = ROOT / "data" / name
        if not p.exists():
            continue
        for line in p.open(encoding="utf-8", errors="replace"):
            try:
                r = json.loads(line)
            except Exception:
                continue
            cid = str(r.get("ContentID") or "")
            cl = r.get("CommentInfoList") or []
            if not cid or not cl:
                continue
            texts = []
            for c in cl:
                t = _EM.sub("", str(c.get("Content") or "")).strip()
                if t and t not in texts:
                    texts.append(t)
            if texts:
                prev = cmap.get(cid) or []
                if len(texts) > len(prev):
                    cmap[cid] = texts
    filled = kept = total_c = 0
    for blk in doc.get("spaces", {}).values():
        for e in blk.get("entries") or []:
            ts = cmap.get(str(e.get("external_id") or "")) or []
            if ts:
                e["comments"] = [{"content": t} for t in ts[:CAP]]
                filled += 1
                total_c += len(e["comments"])
            else:
                e["comments"] = []
                kept += 1
    doc["comments_notice"] = (
        "评论正文为知乎接口 CommentInfoList 真实返回；该接口仅返回 Content，"
        "不返回评论作者/赞同/立场，故这些字段一律缺省并在界面标「作者未返回」，绝不补 0 或编造。")
    doc["comments_total"] = total_c
    CORPUS.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    print(f"回填 {filled} 帖 / {total_c} 条真实评论 · 无评论 {kept} 帖 · 每帖上限 {CAP}", flush=True)
    print(f"文件 {CORPUS.stat().st_size/1048576:.2f} MiB", flush=True)


if __name__ == "__main__":
    main()
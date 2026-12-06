"""合并去重真实语料 · 随时可跑，产出单一语料文件 + 质量统计。

采集是增量并行的，五个知乎侧 JSONL 会有跨文件重复。本脚本按 ContentID 全局去重，
统一质量分层，产出 data/real_corpus_merged.jsonl 与 data/real_corpus_stats.json，
供主对话直接导入产品库。

诚实口径：
  - 只合并**知乎域名**的条目；站外条目（*_web.jsonl）不混入知乎语料。
  - 缺失字段一律保留 None，绝不补 0、绝不生成内容。
  - 字数口径 = len(ContentText) 原始字符数（含换行空格），与项目 seed_corpus.py 同尺。
"""
from __future__ import annotations

import collections
import json
import pathlib
import re
import statistics
import sys

sys.stdout.reconfigure(encoding="utf-8")
ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
ZHIHU_FILES = ["real_harvest_20261205.jsonl", "real_global_zhihu.jsonl", "real_expand_zhihu.jsonl",
               "real_burn_zhihu.jsonl", "real_burn_global.jsonl"]
OUT = DATA / "real_corpus_merged.jsonl"
STATS = DATA / "real_corpus_stats.json"
_HOST = re.compile(r"https?://([^/]+)/")


def tier_of(n: int, v: int, c: int) -> str:
    if n >= 1000 and (v >= 1 or c >= 1):
        return "deep"
    if n >= 500 and (v >= 1 or c >= 1):
        return "good"
    if n >= 500:
        return "long"
    if n >= 300:
        return "short"
    return "fragment"


def main() -> None:
    merged: dict[str, dict] = {}
    per_file = {}
    skipped_nonzhihu = 0
    for name in ZHIHU_FILES:
        f = DATA / name
        if not f.exists():
            per_file[name] = 0
            continue
        n = 0
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue          # 并发追加中的半行
            url = r.get("Url") or ""
            m = _HOST.search(url)
            if m and "zhihu.com" not in m.group(1):
                skipped_nonzhihu += 1
                continue          # 站外内容不混入知乎语料
            key = str(r.get("ContentID") or url or "")
            if not key:
                continue
            n += 1
            text = r.get("ContentText") or ""
            v = int(r.get("VoteUpCount") or 0)
            c = int(r.get("CommentCount") or 0)
            r["_chars"] = len(text)
            r["_tier"] = tier_of(len(text), v, c)
            r["_org_inst"] = "机构" in (r.get("AuthorBadgeText") or "")
            r["_has_comments"] = bool(r.get("CommentInfoList"))
            prev = merged.get(key)
            # 同一条内容多源命中时，保留正文更长的那份
            if prev is None or len(text) > prev.get("_chars", 0):
                merged[key] = r
        per_file[name] = n

    rows = list(merged.values())
    with OUT.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    L = sorted(r["_chars"] for r in rows)
    tiers = collections.Counter(r["_tier"] for r in rows)
    spaces = collections.Counter(r.get("_space") for r in rows)
    by_space = {}
    for s in spaces:
        g = [r for r in rows if r.get("_space") == s]
        by_space[s] = {
            "total": len(g),
            "qualified": sum(1 for r in g if r["_tier"] in ("deep", "good")),
            "ge500": sum(1 for r in g if r["_chars"] >= 500),
            "ge1000": sum(1 for r in g if r["_chars"] >= 1000),
            "upvotes": sum(int(r.get("VoteUpCount") or 0) for r in g),
        }
    stats = {
        "unique_total": len(rows),
        "per_source_file": per_file,
        "skipped_non_zhihu": skipped_nonzhihu,
        "tiers": dict(tiers),
        "qualified_deep_good": tiers.get("deep", 0) + tiers.get("good", 0),
        "chars": {"median": L[len(L) // 2] if L else 0,
                  "mean": round(statistics.mean(L), 1) if L else 0,
                  "max": L[-1] if L else 0},
        "ge": {str(t): sum(1 for x in L if x >= t) for t in (300, 500, 800, 1000, 1203, 1500, 2000)},
        "upvotes_total": sum(int(r.get("VoteUpCount") or 0) for r in rows),
        "upvotes_max": max((int(r.get("VoteUpCount") or 0) for r in rows), default=0),
        "with_comments": sum(1 for r in rows if r["_has_comments"]),
        "comment_texts": sum(len(r.get("CommentInfoList") or []) for r in rows),
        "org_accounts": sum(1 for r in rows if r["_org_inst"]),
        "content_types": dict(collections.Counter(r.get("ContentType") for r in rows)),
        "by_space": by_space,
        "length_ruler": "len(ContentText) 原始字符数，含换行与空格，不含评论",
    }
    STATS.write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"合并完成：{len(rows)} 条唯一知乎内容 → {OUT.name}")
    print(f"  来源: {per_file}  剔除站外 {skipped_nonzhihu} 条")
    print(f"  分层: {dict(tiers)}")
    print(f"  合格(deep+good): {stats['qualified_deep_good']}")
    print(f"  字数 中位{stats['chars']['median']} 均{stats['chars']['mean']} 最长{stats['chars']['max']}")
    print(f"  ≥500字 {stats['ge']['500']} · ≥1000字 {stats['ge']['1000']} · ≥1203字 {stats['ge']['1203']}")
    print(f"  总赞同 {stats['upvotes_total']:,} · 最高 {stats['upvotes_max']:,}")
    print(f"  精选评论 {stats['with_comments']} 条内容 / {stats['comment_texts']} 条评论正文")
    print("  按空间:")
    for s, d in sorted(by_space.items(), key=lambda kv: -kv[1]["total"]):
        print(f"    {s:<10} 共{d['total']:5d} 合格{d['qualified']:5d} ≥1000字{d['ge1000']:5d}")
    print(f"\n统计已写 {STATS.name}")


if __name__ == "__main__":
    main()
"""装载前校验 real_corpus.json —— 专查会让 seed_real 崩或让界面撒谎的问题。

背景（12 代理取证核实）：
  - real_corpus.py:110/112/115 用 e.get(k, default)，**键存在但值为 null 时返回 None**，
    而 models.py 的 sentiment/risk_level/authenticity 是 NOT NULL → IntegrityError。
    默认值兜不住 null，所以必须在这里先拦。
  - matched_brand 空串会被 :114 的 or 兜底填成空间品牌，JSON 与 DB 对不上属预期。
  - comments 只允许 {"content": ...}：接口 CommentInfoList 实测只返回 Content。

用法：python scripts/validate_real_corpus.py [语料路径]
退出码 0 = 可以装载；1 = 有硬问题，别装。
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8")
ROOT = pathlib.Path(__file__).resolve().parents[1]
PATH = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "backend" / "saas" / "real_corpus.json"

NOT_NULL = ("sentiment", "risk_level", "authenticity")
SENTI = {"positive", "negative", "neutral"}
RISK = {"low", "medium", "high", "critical"}
AUTH = {"real_user", "suspected_ad", "suspected_troll", "sarcasm"}


def main() -> int:
    doc = json.loads(PATH.read_text(encoding="utf-8"))
    spaces = doc.get("spaces") or {}
    rows = [(k, e) for k, b in spaces.items() for e in (b.get("entries") or [])]
    hard, warn = [], []

    def bad(msg):
        hard.append(msg)

    if not rows:
        bad("语料为空")
    ids = collections.Counter(str(e.get("external_id") or "") for _, e in rows)
    dup = [i for i, n in ids.items() if n > 1]
    if dup:
        bad(f"external_id 重复 {len(dup)} 个（seed_real 会按幂等跳过，实际入库数会少于 total）例:{dup[:3]}")
    if "" in ids:
        bad(f"external_id 空串 {ids['']} 条（seed_real 直接跳过，不会入库）")

    for key, e in rows:
        eid = str(e.get("external_id") or "?")
        for f in NOT_NULL:
            v = e.get(f)
            if v is None:
                bad(f"[{key}] {eid} {f} 为 null → NOT NULL 列会 IntegrityError")
            elif not isinstance(v, str) or not v:
                bad(f"[{key}] {eid} {f} 非非空字符串: {v!r}")
        if e.get("sentiment") not in SENTI:
            bad(f"[{key}] {eid} sentiment 越界: {e.get('sentiment')!r}")
        if e.get("risk_level") not in RISK:
            bad(f"[{key}] {eid} risk_level 越界: {e.get('risk_level')!r}")
        if e.get("authenticity") not in AUTH:
            bad(f"[{key}] {eid} authenticity 越界: {e.get('authenticity')!r}")
        ss = e.get("sentiment_score")
        if not isinstance(ss, (int, float)):
            bad(f"[{key}] {eid} sentiment_score 非数值: {ss!r}")
        up = e.get("upvotes")
        if up is not None and not isinstance(up, int):
            bad(f"[{key}] {eid} upvotes 非 int/None: {up!r}")
        url = e.get("url") or ""
        if not url:
            warn.append(f"[{key}] {eid} url 为空（真实采集条目不该为空）")
        elif "zhihu.com" not in url:
            bad(f"[{key}] {eid} url 非知乎域名: {url[:60]}")
        txt = e.get("content") or ""
        if not txt:
            bad(f"[{key}] {eid} content 为空")
        cc = e.get("content_chars")
        if cc is not None and cc != len(txt):
            bad(f"[{key}] {eid} content_chars={cc} 与实际 {len(txt)} 不符")
        pa = e.get("published_at")
        if pa:
            try:
                dt.datetime.fromisoformat(pa)
            except (TypeError, ValueError):
                bad(f"[{key}] {eid} published_at 不可解析: {pa!r}")
        else:
            warn.append(f"[{key}] {eid} published_at 缺失")
        for c in e.get("comments") or []:
            if not isinstance(c, dict) or set(c) - {"content"}:
                bad(f"[{key}] {eid} comments 含接口未返回的字段: {sorted(set(c) - {'content'})}")
            elif not (c.get("content") or "").strip():
                bad(f"[{key}] {eid} comments 有空正文")
        if e.get("is_demo") is not False:
            bad(f"[{key}] {eid} is_demo 不为 False")
        if e.get("source") != "zhihu_open_api":
            warn.append(f"[{key}] {eid} source={e.get('source')!r}")

    lens = sorted(len(e.get("content") or "") for _, e in rows)
    per = {k: len(b.get("entries") or []) for k, b in spaces.items()}
    nc = sum(len(e.get("comments") or []) for _, e in rows)
    ncp = sum(1 for _, e in rows if e.get("comments"))
    print(f"文件 {PATH.name} · total字段={doc.get('total')} · 实际={len(rows)} · 模型={doc.get('analysis_model')}")
    print(f"每空间 {per}")
    print(f"字数 min/中位/max = {lens[0]}/{lens[len(lens)//2]}/{lens[-1]} · ≥500字 {sum(1 for x in lens if x>=500)} · ≥1000字 {sum(1 for x in lens if x>=1000)} · ≥1200字 {sum(1 for x in lens if x>=1200)}")
    print(f"评论 {nc} 条 / {ncp} 帖 · 赞同合计 {sum(int(e.get('upvotes') or 0) for _, e in rows):,}")
    if doc.get("total") != len(rows):
        bad(f"顶层 total={doc.get('total')} 与实际 {len(rows)} 不符")
    print(f"\n硬问题 {len(hard)} 条 · 提醒 {len(warn)} 条")
    for m in hard[:25]:
        print("  [硬] " + m)
    if len(hard) > 25:
        print(f"  … 另 {len(hard)-25} 条")
    for m in warn[:8]:
        print("  [提醒] " + m)
    if len(warn) > 8:
        print(f"  … 另 {len(warn)-8} 条提醒")
    print("\n结论：" + ("✗ 别装载，先修硬问题" if hard else "✓ 可以装载"))
    return 1 if hard else 0


if __name__ == "__main__":
    raise SystemExit(main())
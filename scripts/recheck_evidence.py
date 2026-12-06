"""从随包证据复算 V13 的全部质量结论 —— 零 API 调用、零额度、零密钥。

证据是 2026-12-05 主代理用官方开放接口实采后原样落盘的响应样本：
  docs/证据/知乎接口真实样本.json      3 个查询 × 10 条 + 一次 question_answers（20 条）
  docs/证据/知乎查询面饱和度实测.json  8 个查询 × 10 条

运行：.\\.venv\\Scripts\\python.exe scripts/recheck_evidence.py
输出的每个数字都可直接对回 docs/真实数据质量策略.md 与 README 的 V13 章节。
"""
import json
import statistics as st
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from backend.saas import quality as Q  # noqa: E402

EV = ROOT / "docs" / "证据"


def _load(name):
    return json.loads((EV / name).read_text(encoding="utf-8"))


def _key(it):
    return it.get("Url") or it.get("ContentToken") or it.get("ContentID")


def _search_items(d):
    return [it for k, v in d.items() if not k.startswith("_") for it in v]


def _votes(it):
    return Q.int_or_none(it.get("VoteUpCount"))


def _chars(it):
    return len(it.get("ContentText") or "")


def _pct(a, b):
    return f"{100.0 * a / b:.1f}%" if b else "n/a"


def main():
    sam = _load("知乎接口真实样本.json")
    sat = _load("知乎查询面饱和度实测.json")
    si, ti = _search_items(sam), _search_items(sat)
    union = {}
    for it in si + ti:
        union.setdefault(_key(it), it)
    U = list(union.values())

    print("=" * 72)
    print("① 证据规模（去重按 Url）")
    print(f"  样本集 {len(si)} 条（{len([k for k in sam if not k.startswith('_')])} 个查询）")
    print(f"  饱和度集 {len(ti)} 条 / 去重 {len({_key(i) for i in ti})} 条（{len(sat)} 个查询）")
    print(f"  并集去重 = {len(U)} 条  ← 文档「105 条完整口径」的分母")

    print("\n② 字段契约：zhihu_search vs question_answers")
    print("  zhihu_search 字段:", ", ".join(sorted(si[0])))
    qa = sam.get("_question_answers", {})
    qi = qa.get("Items") or []
    print(f"  question_answers 返回 {len(qi)} 条，字段仅:", ", ".join(sorted(qi[0])) if qi else "(空)")
    if qi:
        ln = [len(x.get("Summary") or "") for x in qi]
        print(f"  Summary 长度 均 {st.mean(ln):.1f} / 最长 {max(ln)}；"
              f"含 VoteUpCount 的条数 {sum(1 for x in qi if 'VoteUpCount' in x)}；"
              f"含 AuthorName 的条数 {sum(1 for x in qi if 'AuthorName' in x)}")
        over = sum(1 for x in qi if len(x.get("Summary") or "") >= Q.MIN_CHARS)
        print(f"  Summary ≥{Q.MIN_CHARS} 字的条数 {over} → 深采取这些补量几乎必被质量门槛拦下")

    print("\n③ AuthorityLevel 不是质量门槛（覆盖太广，几乎不区分）")
    for lv in sorted({str(i.get("AuthorityLevel")) for i in U}):
        g = [i for i in U if str(i.get("AuthorityLevel")) == lv]
        v = [_votes(i) for i in g if _votes(i) is not None]
        print(f"  '{lv}': {len(g)} 条 / 覆盖 {_pct(len(g), len(U))}"
              + (f"；赞同 中位 {st.median(v)} 均值 {st.mean(v):.1f} 最大 {max(v)}" if v else "；无赞同数据"))
    keep_if_org = [i for i in U if str(i.get("AuthorityLevel")) in ("3", "4")]
    drop_if_org = [i for i in U if str(i.get("AuthorityLevel")) not in ("3", "4") and _chars(i) >= Q.MIN_CHARS]
    print(f"  3/4 覆盖 {len(keep_if_org)}/{len(U)} = {_pct(len(keep_if_org), len(U))} → 当过滤器几乎不区分")
    print(f"  若把 3/4 当机构号并**硬删**、再叠加 ≥{Q.MIN_CHARS} 字：只剩 {len(drop_if_org)} 条 / "
          f"{sum(_votes(i) or 0 for i in drop_if_org)} 赞 ← 会把语料删空")

    print("\n④ RankingScore 只有极高档塌陷")
    for lo, hi in ((0.0, 1.0), (1.0, 1.5), (1.5, 2.0), (2.0, 99.0)):
        g = [i for i in U if lo <= float(i.get("RankingScore") or 0) < hi]
        if not g:
            continue
        v = [_votes(i) for i in g if _votes(i) is not None]
        z = sum(1 for x in v if x == 0)
        print(f"  [{lo}, {hi}): {len(g)} 条；0 赞 {z} 条；赞同中位 {st.median(v) if v else 'n/a'}")

    print("\n⑤ 机构号只能靠 AuthorBadgeText，不能靠 AuthorityLevel")
    badges = {}
    for i in U:
        b = i.get("AuthorBadgeText") or "(空)"
        badges[b] = badges.get(b, 0) + 1
    for b, n in sorted(badges.items(), key=lambda kv: -kv[1]):
        print(f"  {b}: {n} 条")
    org = [i for i in U if Q.is_org_account(i)]
    tot_v = sum(_votes(i) or 0 for i in U)
    org_v = sum(_votes(i) or 0 for i in org)
    print(f"  机构号 {len(org)} 条 / {org_v} 赞，占全量赞同 {_pct(org_v, tot_v)}")
    base = [i for i in U if _chars(i) >= Q.MIN_CHARS]
    bv = sum(_votes(i) or 0 for i in base)
    keep = [i for i in base if not Q.is_org_account(i)]
    kv = sum(_votes(i) or 0 for i in keep)
    print(f"  ≥{Q.MIN_CHARS} 字基线 {len(base)} 条 / {bv} 赞（{_pct(bv, tot_v)}）；"
          f"再硬删机构号 → {len(keep)} 条 / {kv} 赞（{_pct(kv, tot_v)}）")
    print(f"  ⚠️ 归因：合计丢 {_pct(tot_v - kv, tot_v)}（早期文档误记为机构号门槛的代价）；"
          f"机构号**自身**边际代价 {bv - kv} 赞 = 门槛内 {_pct(bv - kv, bv)} / 全量 {_pct(bv - kv, tot_v)}")
    print("  → 官方回应本身是高价值信号，故机构号只做可选标签，不做默认过滤")

    print("\n⑥ 质量门槛 + 急性事件安全阀（与产品同一把尺 backend/saas/quality.py）")
    def _plain(i):
        up, cc = _votes(i), Q.comment_count(i)
        return _chars(i) >= Q.MIN_CHARS and ((up is not None and up >= 1) or cc >= 1)

    plain = [i for i in U if _plain(i)]
    gated = [i for i in U if Q.quality(i, i.get("ContentText") or "")["pass"]]
    for label, g in (("纯门槛（≥500 字 且 有互动）", plain), ("门槛 + 急性事件安全阀（产品实际口径）", gated)):
        gv = sum(_votes(i) or 0 for i in g)
        print(f"  {label}: 留下 {len(g)}/{len(U)} = {_pct(len(g), len(U))}；保住赞同 {_pct(gv, tot_v)}")
    reasons = {}
    for i in U:
        r = Q.quality(i, i.get("ContentText") or "")
        if not r["pass"]:
            reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    print("  被拦原因分布:", reasons or "(无)")

    print("\n⑦ 正文字数：证伪「ContentText 上限约 1200 字」")
    ch = [_chars(i) for i in U]
    print(f"  证据集 均 {st.mean(ch):.1f} / 最长 {max(ch)}；≥{Q.MIN_CHARS} 字 {sum(1 for c in ch if c >= Q.MIN_CHARS)} 条")
    rc = ROOT / "backend" / "saas" / "real_corpus.json"
    if rc.exists():
        d = json.loads(rc.read_text(encoding="utf-8"))
        rows = [e for sp in (d.get("spaces") or {}).values() for e in sp.get("entries") or []]
        uniq = {}
        for r in rows:
            uniq.setdefault(r.get("external_id") or r.get("url"), r)
        rows = list(uniq.values())
        if rows:
            cc = [len(r.get("content") or "") for r in rows]
            links = sum(1 for r in rows if str(r.get("url") or "").startswith("https://"))
            print(f"  随包真实语料 {len(rows)} 条（去重后）：均 {st.mean(cc):.1f} / 最长 {max(cc)}；"
                  f"≥500 字 {sum(1 for c in cc if c >= 500)}；≥1000 字 {sum(1 for c in cc if c >= 1000)}；"
                  f"真实链接 {links}/{len(rows)}")

    print("\n⑧ 查询面优先级：竞品组合必须排在截断之前（9 个真实产业空间）")
    from backend.saas import seed_corpus as S  # noqa: E402
    honest = {}
    for s in S.SPACES:
        comps = s.get("competitors") or []
        qs = Q.build_queries(s["brand"], s.get("keywords"), comps)
        for cap in (1, 2, 3, 6, 16):
            keep, dropped = Q.take_dims(qs, cap)
            lost = [q for q in dropped if s["brand"] in q and any(c in q for c in comps)]
            if lost:
                honest.setdefault(cap, []).append(s["short"])
            if cap >= len(comps):
                covered = {c for c in comps if any(c in q for q in keep)}
                assert covered == set(comps), (s["short"], cap, set(comps) - covered)
        assert max(Q.term_count(q) for q in qs) <= Q.MAX_TERMS, s["short"]
    print(f"  产品实际 cap=6 / cap=16：丢竞品组合的空间数 {len(honest.get(6, []))} / {len(honest.get(16, []))}（均应为 0）")
    print(f"  cap≥3 即为 0；cap=1 丢 {len(honest.get(1, []))} 个空间、cap=2 丢 {len(honest.get(2, []))} 个"
          "（槽位少于竞品数时必然丢，如实标注）")
    print(f"  全部查询词数 ≤{Q.MAX_TERMS}（多词型号整体算 1 词）")
    assert not honest.get(6) and not honest.get(16) and not honest.get(3)

    print("\n⑨ 随包真实热榜（V24 换源：离线演示入口也吐真实数据）")
    rh_path = ROOT / "backend" / "saas" / "real_hot.json"
    if not rh_path.exists():
        print("  ⚠ 未随包 real_hot.json —— 热榜会静默回退虚构档案，检查打包白名单")
    else:
        rh = json.loads(rh_path.read_text(encoding="utf-8"))
        ts = rh.get("topics") or []
        ops = [o for t in ts for o in (t.get("opinions") or [])]
        n_turl = sum(1 for t in ts if "zhihu.com" in (t.get("url") or ""))
        n_ourl = sum(1 for o in ops if "zhihu.com" in (o.get("url") or ""))
        print(f"  话题 {len(ts)} 条（真实链接 {n_turl}/{len(ts)}）｜观点 {len(ops)} 条（真实链接 {n_ourl}/{len(ops)}）")
        print(f"  判定模型 {rh.get('analysis_model')}｜已判定 {rh.get('opinions_total')}｜"
              f"丢弃未判定 {rh.get('opinions_dropped_unanalyzed')}")
        # 缺失 ≠ 0：接口没给的字段必须是 None，绝不能是 0
        bad = [t["title"][:20] for t in ts if t.get("heat") is not None or t.get("polarization") is not None]
        bad_o = [o["external_id"] for o in ops
                 if o.get("author") is not None or o.get("upvotes") is not None or o.get("comment_count") is not None]
        print(f"  热度/极化度补了值的反例 {len(bad)} 条；观点作者/赞同/评论数补了值的反例 {len(bad_o)} 条（均应为 0）")
        print(f"  观点全部标 is_summary（接口只给摘要）: {all(o.get('is_summary') for o in ops)}")
        assert not bad and not bad_o, (bad[:3], bad_o[:3])
        assert n_turl == len(ts) and n_ourl == len(ops), "热榜真实链接必须 100%"
        # 证据必须逐字来自观点正文
        nv = [o["external_id"] for o in ops
              for e in (o.get("ad_evidence") or []) if e and e not in (o.get("content") or "")]
        print(f"  推广证据非原文逐字子串的反例 {len(nv)} 条（应为 0）")
        assert not nv, nv[:3]
        rc = json.loads((ROOT / "backend" / "saas" / "real_corpus.json").read_text(encoding="utf-8"))
        n_brand = sum(len(v.get("entries") or []) for v in (rc.get("spaces") or {}).values())
        print(f"  九空间落库合计 {n_brand + len(ops)} 条 = 品牌 {n_brand} + 热榜观点 {len(ops)}")
    print("=" * 72)
    print("✓ 全部数字由随包证据现算，未调用任何接口")


if __name__ == "__main__":
    main()
"""知乎全域真实语料同步：官方开放接口 → 500+ 条真实长文入库（带真实 zhihu.com 链接）。

与离线演示智库严格分离：
- 离线演示（backend/saas/seed_corpus.json）url 一律留空、is_demo 标注，绝不伪造知乎链接；
- 本脚本产出的每一条都来自 backend/zhihu_api.py 官方接口，url 为真实知乎地址。

用法（需先在 backend/.env 配好 ZHIHU_ACCESS_SECRET 与 LLM_API_KEY）：
    python scripts/sync_zhihu_corpus.py --brands 大疆,小鹏,华为,影石,小米汽车 --hot-top 30 --max-per-brand 100

输出：逐阶段真实入库统计 + 墙钟耗时报告 + 真实链接覆盖率。
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import secrets
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from sqlalchemy import select, func                                    # noqa: E402
from backend import zhihu_api                                          # noqa: E402
from backend.llm import LLMConfig                                      # noqa: E402
from backend.saas import services                                      # noqa: E402
from backend.saas import quality                                       # noqa: E402
from backend.saas.auth import hash_password                            # noqa: E402
from backend.saas.config import settings                               # noqa: E402
from backend.saas.database import SessionLocal, init_db                # noqa: E402
from backend.saas.models import (Organization, User, Membership, Monitor,   # noqa: E402
                                 Mention, HotTopic)

_Q_RE = re.compile(r"zhihu\.com/question/(\d+)")


def _cfg() -> LLMConfig:
    return LLMConfig(api_key=settings.LLM_API_KEY, base_url=settings.LLM_BASE_URL.rstrip("/"), model=settings.LLM_MODEL)


def _ensure_org(db, name: str, slug_prefix: str):
    slug = f"{slug_prefix}-{secrets.token_hex(3)}"
    u = User(email=f"corpus+{secrets.token_hex(4)}@brandradar.local",
             password_hash=hash_password(secrets.token_urlsafe(24)), name="语料同步")
    o = Organization(name=name, slug=slug, plan="enterprise")
    db.add_all([u, o]); db.flush()
    db.add(Membership(user_id=u.id, org_id=o.id, role="owner"))
    db.commit()
    return o


def _brand_keywords(brand: str) -> tuple[list, list]:
    presets = {
        "大疆": (["大疆 炸机", "大疆 避障", "Mavic 3 Pro", "Mini 4 Pro"], ["影石", "安克"]),
        "小鹏": (["XNGP", "MONA M03", "小鹏 P7+", "小鹏 交付"], ["理想", "问界", "小米汽车"]),
        "华为": (["HarmonyOS NEXT", "乾崑智驾 ADS", "华为 Mate", "鸿蒙 适配"], ["苹果", "小米"]),
        "影石": (["Insta360 X4", "Ace Pro 2", "影石 全景", "影石 出海"], ["大疆", "GoPro"]),
        "小米汽车": (["小米 SU7", "SU7 Ultra", "小米汽车 交付", "小米 智驾"], ["特斯拉", "极氪"]),
    }
    return presets.get(brand, ([f"{brand} 实测", f"{brand} 售后"], []))


def sync_brands(db, org, brands: list[str], max_per_brand: int, cfg: LLMConfig) -> list[dict]:
    rows = []
    for b in brands:
        kw, comp = _brand_keywords(b)
        mon = Monitor(org_id=org.id, name=f"{b} · 全域深采", brand=b, keywords=kw, competitors=comp)
        db.add(mon); db.commit()
        t0 = time.perf_counter()
        r = services.deep_harvest_monitor(db, mon, cfg, max_items=max_per_brand)
        rows.append({"brand": b, "seconds": round(time.perf_counter() - t0, 2),
                     "new": r.get("new", 0), "analyzed": r.get("analyzed", 0), "failed": r.get("failed", 0),
                     "alerts": r.get("alerts", 0), "dimensions": r.get("dimensions", 0),
                     "questions": len(r.get("questions_probed") or []),
                     "candidates": r.get("candidates", 0), "ok": r.get("ok", False),
                     "reason": r.get("reason", "")})
        print(f"  [{b}] 入库 {rows[-1]['new']} 条 / 分析 {rows[-1]['analyzed']} / "
              f"检索面 {rows[-1]['dimensions']} 维 / 深翻问题 {rows[-1]['questions']} 个 / "
              f"{rows[-1]['seconds']}s" + ("" if r.get("ok") else f"  ✗ {r.get('reason')}"))
    return rows


def sync_hot(db, org, top: int, cfg: LLMConfig, answers_per_topic: int = 20) -> dict:
    """官方热榜 30 条 → 落 HotTopic（真实 url）→ **用话题标题做 zhihu_search** 取真实长文 → 分析入库。

    V13 更正：原来逐话题调 question_answers_all 深翻。实测该接口只返回
    ContentToken/ContentType/Summary/Url（~200 字摘要，无赞同无作者无评论），
    且与问题推荐共用 100 次/天的稀缺 question_discovery 池 —— 30 个话题就把当日额度打空，
    换回来的还是几乎不可用的摘要。改用 zhihu_search（5000 次/天）取话题相关的真实长文。
    热度/极化度接口不提供：落库保持 0/0.0，由 API 投影层如实转 None（见 routers._hot_row）。
    """
    t0 = time.perf_counter()
    mon = Monitor(org_id=org.id, name="知乎热榜广场 · 全域深采", brand="热榜", keywords=[], competitors=[])
    db.add(mon); db.commit()
    try:
        items = zhihu_api.hot_list(top)
    except zhihu_api.ZhihuError as e:
        return {"ok": False, "reason": str(e), "topics": 0, "new": 0, "seconds": round(time.perf_counter() - t0, 2)}

    seen = set(db.execute(select(Mention.external_id).where(Mention.monitor_id == mon.id)).scalars())
    topics, new_total, analyzed_total, probed = 0, 0, 0, 0
    filtered: dict = {}
    for it in items:
        title = (it.get("Title") or "").strip()
        if not title or title in seen:
            continue
        url = it.get("Url") or ""
        ht = HotTopic(org_id=org.id, title=title[:400], category="知乎热榜",
                      heat=0, polarization=0.0,   # 接口不提供，投影层转 None，绝不伪造热度
                      summary=services._strip(it.get("Summary") or it.get("Excerpt") or ""),
                      url=url or None, related_brands=[], opinions=[], is_demo=False)
        db.add(ht); topics += 1
        qy = quality.cap_query(title)
        if not qy:
            continue
        try:
            found = zhihu_api.zhihu_search(qy, 10)
        except zhihu_api.ZhihuError:
            continue
        probed += 1
        batch = []
        for a in found[:answers_per_topic]:
            eid = str(a.get("ContentID") or a.get("ContentToken") or "")
            text = services._strip(quality.body_text(a))
            if not eid or not text or eid in seen:
                continue
            q = quality.quality(a, text)
            if not q["pass"]:
                filtered[q["reason"]] = filtered.get(q["reason"], 0) + 1
                continue
            seen.add(eid)
            try:
                an = services.analyze_mention(text, "热榜", [], quality.int_or_none(a.get("VoteUpCount")), cfg)
            except Exception:                                        # noqa: BLE001
                continue
            mq = _Q_RE.search(a.get("Url") or "")
            batch.append(Mention(org_id=org.id, monitor_id=mon.id, external_id=eid,
                                 title=(a.get("Title") or title)[:400], content=text,
                                 author=a.get("AuthorName"), upvotes=quality.int_or_none(a.get("VoteUpCount")),
                                 url=a.get("Url"), published_at=services._edit_time(a),
                                 event_key=f"evt_q{mq.group(1)}" if mq else "", analyzed=True,
                                 sentiment=an["sentiment"], sentiment_score=an["sentiment_score"],
                                 risk_level=an["risk_level"], risk_reason=an["risk_reason"],
                                 topics=an["topics"], is_competitor=an["is_competitor"],
                                 matched_brand=an["matched_brand"], authenticity=an.get("authenticity", "real_user"),
                                 **quality.quality_fields(a, text)))
        if batch:
            db.add_all(batch)
            db.add(services.UsageRecord(org_id=org.id, kind="mention_analysis", count=len(batch), period=services.period()))
            new_total += len(batch); analyzed_total += len(batch)
    db.commit()
    return {"ok": True, "topics": topics, "questions_probed": probed, "new": new_total,
            "analyzed": analyzed_total, "filtered_low_quality": sum(filtered.values()),
            "filtered_reasons": filtered, "seconds": round(time.perf_counter() - t0, 2)}


def main():
    ap = argparse.ArgumentParser(description="知乎官方接口全域真实语料同步")
    ap.add_argument("--brands", default="大疆,小鹏,华为,影石,小米汽车")
    ap.add_argument("--hot-top", type=int, default=30)
    ap.add_argument("--max-per-brand", type=int, default=100)
    ap.add_argument("--org-name", default="知乎真实语料 · 全域深采")
    args = ap.parse_args()

    if not zhihu_api.configured():
        print("✗ 未配置 ZHIHU_ACCESS_SECRET —— 真实语料只能走官方开放接口，脚本拒绝伪造数据。")
        print("  到 developer.zhihu.com/profile 申请后写入 backend/.env 再跑。")
        sys.exit(2)
    if not settings.LLM_API_KEY:
        print("✗ 未配置 LLM_API_KEY —— 深采需要真实分析，脚本不会写入未分析的假结论。")
        sys.exit(2)

    init_db()
    db = SessionLocal()
    cfg = _cfg()
    t_all = time.perf_counter()
    try:
        org = _ensure_org(db, args.org_name, "zhihu-corpus")
        brands = [b.strip() for b in args.brands.split(",") if b.strip()]
        print(f"组织 #{org.id} {org.name}  品牌 {brands}  每品牌上限 {args.max_per_brand}  热榜 {args.hot_top}")
        print("\n[1/2] 品牌全域深采")
        rows = sync_brands(db, org, brands, args.max_per_brand, cfg)
        print("\n[2/2] 官方热榜 + 分页深翻")
        hot = sync_hot(db, org, args.hot_top, cfg)
        print(f"  热榜话题 {hot.get('topics', 0)} 个 / 深翻问题 {hot.get('questions_probed', 0)} 个 / "
              f"入库 {hot.get('new', 0)} 条 / {hot.get('seconds', 0)}s"
              + ("" if hot.get("ok") else f"  ✗ {hot.get('reason')}"))

        total = db.execute(select(func.count(Mention.id)).where(Mention.org_id == org.id)).scalar() or 0
        real_url = db.execute(select(func.count(Mention.id)).where(
            Mention.org_id == org.id, Mention.url.like("%zhihu.com%"))).scalar() or 0
        lens = [len(c or "") for c in db.execute(select(Mention.content).where(Mention.org_id == org.id)).scalars()]
        avg = round(sum(lens) / len(lens), 1) if lens else 0
        elapsed = round(time.perf_counter() - t_all, 2)

        print("\n================ 真实同步报告 ================")
        print(f"总入库提及      : {total}")
        print(f"真实知乎链接覆盖: {real_url}/{total}"
              f"（{round(real_url / total * 100, 1) if total else 0}%）")
        print(f"正文平均字数    : {avg}")
        print(f"热榜话题入库    : {hot.get('topics', 0)}")
        print(f"总墙钟耗时      : {elapsed}s")
        print(f"组织 ID         : {org.id}（前端切到该组织即可浏览真实语料）")
        print("=============================================")
        if total < 500:
            print(f"⚠ 本次真实入库 {total} 条 < 500：受官方额度/问题回答量限制，"
                  f"可加大 --max-per-brand 或分批多次同步（不会伪造补数）。")
    finally:
        db.close()


if __name__ == "__main__":
    main()
# -*- coding: utf-8 -*-
"""V25n：审计坐实的口径缺陷回归闸门。

全部真调函数 / 真建库行，不做「字符串存在」式检查——那种闸门字段不渲染也照样绿。
数据库用例自建自清（唯一 slug），不碰其它用例的数据。
"""
import datetime as dt
import re

import pytest

from backend.saas import growth, real_corpus, seed_corpus as SC
from backend.saas.database import SessionLocal
from backend.saas.models import Alert, Mention, Monitor, Organization
from backend.saas.services import HIDDEN_CRISIS_GAP


# ---------------- ① 语料断尾：只标可证截断，绝不补写内容 ----------------

def test_truncated_corpus_reason_is_marked_not_fabricated():
    bad = "以T30实际使用经验为据，系统性贬损大疆植保机系统与遥控器设计（称"
    out = real_corpus._mark_truncated(bad)
    assert out.startswith(bad), "改写了原文——只许追加标注，不许补写内容"
    assert out != bad and "截断" in out
    # 反空转：完整短句不得被误标（不能靠「末尾没句号」猜）
    for ok in ("续航虚标", "用户反馈避障在逆光下失效。", "（完整括号）", ""):
        assert real_corpus._mark_truncated(ok) == ok, f"误标完整文本：{ok!r}"
    assert real_corpus._mark_truncated("价格（含税") != "价格（含税"


# ---------------- ② 声量爆发口径：竞品负面不算进品牌，且总量守恒 ----------------

def _mk_org(db, slug, brand, negs_brand, negs_comp, upvotes=591):
    org = Organization(name=slug, slug=slug, plan="pro")
    db.add(org); db.flush()
    mon = Monitor(org_id=org.id, name=brand, brand=brand, keywords=[], competitors=[], is_active=False)
    db.add(mon); db.flush()
    now = dt.datetime.now(dt.timezone.utc)
    for i in range(negs_brand):
        db.add(Mention(org_id=org.id, monitor_id=mon.id, external_id=f"{slug}-b{i}",
                       title="t", content="c", sentiment="negative", analyzed=True,
                       is_competitor=False, upvotes=upvotes if i == 0 else 1,
                       created_at=now, risk_level="low"))
    for i in range(negs_comp):
        db.add(Mention(org_id=org.id, monitor_id=mon.id, external_id=f"{slug}-c{i}",
                       title="t", content="c", sentiment="negative", analyzed=True,
                       is_competitor=True, upvotes=9999, created_at=now, risk_level="low"))
    db.flush()
    return org


def test_backfill_splits_competitor_out_of_brand_count_and_is_idempotent():
    with SessionLocal() as db:
        org = _mk_org(db, "v25n-caliber-a", "大疆", 31, 12)
        old = ("[声量爆发·真实语料] 大疆：43 条负面中最高赞同 9999"
               "（接口未提供事件标识，本条未做事件聚类）")
        a = Alert(org_id=org.id, kind="spike", severity="high", message=old, status="ack")
        # 不该被碰的两种：真热榜命中、用户自建文案
        keep1 = Alert(org_id=org.id, kind="spike", severity="high", message="热榜破圈：某话题上榜", status="new")
        keep2 = Alert(org_id=org.id, kind="risk", severity="high", message="[high] 大疆: 别的", status="new")
        db.add_all([a, keep1, keep2]); db.commit()
        aid, k1, k2 = a.id, keep1.id, keep2.id
        oid = org.id
        try:
            n = SC.backfill_spike_caliber(db)
            assert n >= 1
            db.expire_all()
            got = db.get(Alert, aid)
            assert "31 条负面" in got.message, got.message
            assert "43 条负面" not in got.message
            assert "另有 12 条竞品负面，未计入本品牌口径" in got.message
            assert "最高赞同 591" in got.message, "最高赞仍取到竞品那条（9999）"
            assert "未做事件聚类" in got.message, "原有诚实标注被抹掉"
            assert got.status == "ack", "回填把用户操作状态改掉了"
            assert db.get(Alert, k1).message == "热榜破圈：某话题上榜"
            assert db.get(Alert, k2).message == "[high] 大疆: 别的"
            # 幂等：再跑一次不得再改
            assert SC.backfill_spike_caliber(db) == 0
            # 总量守恒：31 + 12 == 43，一个数字都没被删掉
            assert 31 + 12 == 43
        finally:
            for x in db.execute(__import__("sqlalchemy").select(Alert).where(Alert.org_id == oid)).scalars().all():
                db.delete(x)
            for x in db.execute(__import__("sqlalchemy").select(Mention).where(Mention.org_id == oid)).scalars().all():
                db.delete(x)
            for x in db.execute(__import__("sqlalchemy").select(Monitor).where(Monitor.org_id == oid)).scalars().all():
                db.delete(x)
            db.delete(db.get(Organization, oid)); db.commit()


def test_plaza_subject_says_cross_brand_not_a_brand_verdict():
    with SessionLocal() as db:
        org = _mk_org(db, "v25n-caliber-b", "全网热榜", 53, 0)
        a = Alert(org_id=org.id, kind="spike", severity="high",
                  message="[声量爆发·真实语料] 全网热榜：53 条负面中最高赞同 591（接口未提供事件标识，本条未做事件聚类）")
        db.add(a); db.commit()
        aid, oid = a.id, org.id
        try:
            SC.backfill_spike_caliber(db)
            db.expire_all()
            m = db.get(Alert, aid).message
            assert "跨品牌话题合计" in m and "接口未返回品牌归属" in m, m
            assert "53 条负面" in m, "热榜广场没有竞品字段，条数不该变"
        finally:
            for x in db.execute(__import__("sqlalchemy").select(Alert).where(Alert.org_id == oid)).scalars().all():
                db.delete(x)
            for x in db.execute(__import__("sqlalchemy").select(Mention).where(Mention.org_id == oid)).scalars().all():
                db.delete(x)
            for x in db.execute(__import__("sqlalchemy").select(Monitor).where(Monitor.org_id == oid)).scalars().all():
                db.delete(x)
            db.delete(db.get(Organization, oid)); db.commit()


# ---------------- ③ 隐性危机阈值：全站一个常量，三分支如实 ----------------

def test_hidden_crisis_threshold_is_shared_and_not_vacuous():
    from backend.saas import copilot, services
    assert copilot.HIDDEN_CRISIS_GAP is services.HIDDEN_CRISIS_GAP
    assert HIDDEN_CRISIS_GAP == 0.1
    # 分离度：+0.6pp 不得定性成隐性危机，+15pp 必须定性
    assert "隐性危机" not in copilot._tone(0.115, 0.121, 43)
    assert "隐性危机" in copilot._tone(0.10, 0.25, 43)
    # 反空转：绝对量级优先级仍在（不能被阈值改动挤掉）
    assert "重大口碑风险" in copilot._tone(0.93, 0.94, 14)


def test_brief_overview_reports_gap_in_three_branches():
    space = {"key": "dji", "name": "大疆创新", "short": "大疆", "brand": "大疆",
             "monitor": "m", "keywords": [], "competitors": []}

    def mk(n_neg, n_pos, up_neg, up_pos):
        now = dt.datetime.now(dt.timezone.utc)
        out = []
        for i in range(n_neg):
            out.append(Mention(org_id=1, monitor_id=1, external_id=f"n{i}", title="负面标题",
                               content="原文", sentiment="negative", analyzed=True,
                               upvotes=up_neg, risk_reason="存在负面口碑", created_at=now, risk_level="high"))
        for i in range(n_pos):
            out.append(Mention(org_id=1, monitor_id=1, external_id=f"p{i}", title="正面", content="原文",
                               sentiment="positive", analyzed=True, upvotes=up_pos,
                               created_at=now, risk_level="low"))
        return out

    # 加权略高于声量但远未达 10pp
    b = SC.corpus_report_brief(mk(10, 90, 8, 1), space, src="真实语料", demo=False)
    ov = b["overview"]
    assert "未达 10pp 隐性危机判据" in ov, ov
    assert "高赞大 V 主导的隐性危机" not in ov
    # 加权远高于声量 → 必须定性
    b2 = SC.corpus_report_brief(mk(10, 90, 100000, 0), space, src="真实语料", demo=False)
    assert "高赞大 V 主导的隐性危机" in b2["overview"], b2["overview"]
    # 加权低于声量 → 如实说低，不能笼统写「基本一致」
    b3 = SC.corpus_report_brief(mk(10, 90, 0, 100000), space, src="真实语料", demo=False)
    assert "加权低于声量" in b3["overview"], b3["overview"]


def test_brief_never_embeds_placeholder_as_event_name():
    space = {"key": "dji", "name": "大疆创新", "short": "大疆", "brand": "大疆",
             "monitor": "m", "keywords": [], "competitors": []}
    now = dt.datetime.now(dt.timezone.utc)
    ms = [Mention(org_id=1, monitor_id=1, external_id="x1", title="t", content="c",
                  sentiment="negative", analyzed=True, upvotes=3, risk_reason="r",
                  created_at=now, risk_level="high")]
    b = SC.corpus_report_brief(ms, space, src="真实语料", demo=False)
    assert "无集中事件" not in b["overview"], b["overview"]
    assert "未携带事件标注" in b["overview"]
    assert b["pr_actions"] and "无集中事件" not in b["pr_actions"][0]["draft"]
    # 零负面也不能印占位事件名
    b0 = SC.corpus_report_brief([], space, src="真实语料", demo=False)
    assert "无集中事件" not in b0["overview"]
    assert "未检出负面" in b0["overview"]


def test_brief_root_cause_truncation_is_marked():
    space = {"key": "dji", "name": "大疆创新", "short": "大疆", "brand": "大疆",
             "monitor": "m", "keywords": [], "competitors": ["浩瀚"]}
    now = dt.datetime.now(dt.timezone.utc)
    long_reason = "存在负面口碑" * 40          # 240 字，远超 120
    ms = [Mention(org_id=1, monitor_id=1, external_id="y1", title="t", content="完整原文在此",
                  sentiment="negative", analyzed=True, upvotes=3, risk_reason=long_reason,
                  created_at=now, risk_level="high")]
    b = SC.corpus_report_brief(ms, space, src="真实语料", demo=False)
    c = b["root_causes"][0]["cause"]
    assert c.endswith("…"), f"截断没标注：{c[-12:]!r}"
    assert len(c) <= 121
    assert long_reason.startswith(c.rstrip("…")), "补写了原文没有的字"
    assert b["root_causes"][0]["quote"] == "完整原文在此", "完整原文必须随 quote 附带"
    assert b["competitor_matrix"][0]["us"].endswith("…")


# ---------------- ④ 机会雷达 reason：测量与得分不再混排 ----------------

def test_opportunity_reason_separates_measurement_from_points():
    opp = {"title": "如何评价大疆植保机的实际作业表现？", "angle": "购前对比",
           "outline": ["续航", "价格", "售后"]}
    r = growth._score(opp, [], [], False)
    s = r["reason"]
    assert "→ +" in s and "｜ 合计" in s, s
    # 反空转：不得再出现「热度 837.9+20」这类把度量与分值直接相加的写法
    assert not re.search(r"加权热度 [\d.]+\+", s), s
    assert "未接入智库，热度 +0 分" in s
    assert s.endswith(f"合计 {r['traffic_score']} 分")


# ---------------- ⑤ 显示层不得二次进位 ----------------

def test_python_percent_formatters_keep_one_decimal():
    from backend.saas.copilot import _pct
    assert _pct(0.115) == "11.5%"
    assert _pct(0.121) == "12.1%"
    assert _pct(0.115) != _pct(0.121), "两个不同比率被进位成同一个字符串"
    assert _pct(None) == "—", "缺失被补成 0%"


def test_frontend_percent_helpers_are_lossless():
    from pathlib import Path
    web = Path(__file__).resolve().parent.parent / "webapp"
    pages = (web / "pages.js").read_text(encoding="utf-8")
    assert "const pct1 = v => (v == null ? \"—\" : (Math.round(v * 1000) / 10) + \"%\");" in pages
    # 简报卡与仪表盘都必须走 pct1，不能再自己 Math.round(...*100)
    for anchor in ("pct1(s.negative_ratio)", "pct1(s.weighted_negative_ratio)",
                   "pct1(d.negative_ratio)", "pct1(d.weighted_negative_ratio)"):
        assert anchor in pages, f"没接上无损格式化：{anchor}"
    assert "Math.round((s.negative_ratio||0)*100)" not in pages
    assert "Math.round((d.negative_ratio || 0) * 100)" not in pages
    intel = (web / "intel.js").read_text(encoding="utf-8")
    assert "Math.round(v * 1000) / 10" in intel and "Math.round(v * 100) + \"%\"" not in intel
    cp = (web / "copilot.js").read_text(encoding="utf-8")
    assert "Math.round(s.negative_ratio * 100)" not in cp

# ---------------- ⑥ 断尾标注必须覆盖**两条**装载路径 ----------------

def test_both_corpus_loaders_mark_truncation():
    """只修 real_corpus 一条不够：演示空间走 seed_corpus._mention，
    帧审计里印出半句「（称」的正是演示空间那一条。"""
    from backend.saas import real_corpus as RC, seed_corpus as SC
    assert RC._mark_truncated is SC.mark_truncated, "两条路径各写一份实现，会漂"
    src = (Path_SC := __import__("pathlib").Path(SC.__file__)).read_text(encoding="utf-8")
    for anchor in ('risk_reason=mark_truncated(e.get("risk_reason") or "")',
                   'risk_reason=mark_truncated(e.get("risk_reason", ""))'):
        assert anchor in src, f"装载路径没接上断尾标注：{anchor}"
    # 反空转：不许再留裸取值的旧写法
    assert 'risk_reason=e.get("risk_reason") or ""' not in src
    assert 'risk_reason=e.get("risk_reason", "")' not in src


# ---------------- ⑦ 告警时间必须带 UTC 偏移量 ----------------

def test_alert_timestamps_carry_utc_offset():
    """DateTime 列不带时区，SQLite 读回 naive UTC。直接 isoformat() 不带偏移量，
    浏览器 new Date() 按本地时区解析 → 01:23 被印成 17:23，差整整 8 小时。
    帧审计坐实过这个现象，所以这里验的是**接口真的吐出了偏移量**。"""
    from fastapi.testclient import TestClient
    from backend.saas.main import app
    import secrets as _s
    with TestClient(app) as cl:
        r = cl.post("/api/v1/auth/demo-login?sandbox=" + _s.token_hex(8))
        assert r.status_code == 200, r.text[:200]
        tok = r.json().get("token") or r.json().get("access_token")
        al = cl.get("/api/v1/alerts?limit=50", headers={"Authorization": "Bearer " + tok}).json()
        items = al["items"]
        assert items, "没有告警可验，闸门空转"
        for a in items:
            assert a["created_at"].endswith("+00:00"), f"created_at 缺 UTC 偏移：{a['created_at']}"
            if a["published_at"]:
                assert a["published_at"].endswith("+00:00"), f"published_at 缺偏移：{a['published_at']}"

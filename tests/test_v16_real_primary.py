"""V16 真实语料升为主入口后的诚实性与有界性闸门。

背景：评委落地页 C 位按钮从「离线演示智库」换成「真实语料」。
主路径变了，原先只在次级入口才暴露的几处问题就变成了**评委第一眼看到的东西**，
必须逐条锁死。每条用例都对应一次真实核验发现，不是预防性洁癖。

只跑进程内 TestClient 与纯函数：不打公网、不调知乎/大模型、不读 .env。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _login(c, kind, tag):
    """tag 必须是 8~32 位 hex（服务端契约），否则会被换成随机 tag。"""
    assert re.fullmatch(r"[a-f0-9]{8,32}", tag), tag
    r = c.post(f"/api/v1/auth/{kind}-login?sandbox={tag}")
    assert r.status_code == 200, r.text
    j = r.json()
    return {"Authorization": f"Bearer {j['token']}", "X-Org-Id": str(j["org_id"])}, j


def test_landing_primary_button_is_real_and_boundary_visible():
    """C 位必须是真实入口；演示入口降次级；边界说明必须在按钮旁边就写清楚。

    用源码断言而不是浏览器：这条是**结构契约**（谁在 C 位、有没有边界文案），
    视觉实测另做，两者不能互相替代。
    """
    t = (ROOT / "webapp/app.js").read_text(encoding="utf-8")
    assert 'const realBtn = E("button", "btn block judge-btn"' in t, "真实入口必须占 C 位 judge-btn"
    assert 'const demoBtn = E("button", "btn sec block"' in t, "演示入口必须降为次级"
    i = t.index("demoWrap.append(realBtn")
    assert t[i:i + 120].index("realBtn") < t[i:i + 120].index("demoBtn"), "真实按钮必须排在演示按钮之前"
    assert "原创虚构" in t and "url 一律留空" in t, "边界说明必须点明虚构与留空"
    assert "radar_real_sandbox_v2" in t, "语料重建后必须换沙盒 key，否则老浏览器复用旧组织看不到新语料"


def test_real_org_hot_topics_never_injected_with_demo(c):
    """真实语料组织的热榜**绝不能**被灌演示话题。

    从前 hot_topics_list 对任何组织（含 realcorpus-*）在库空且未配密钥时灌 100 条虚构话题，
    等于把虚构内容混进标着「真实采集」的空间。现在必须返回空 + 说明为什么空。
    """
    H, j = _login(c, "real", "a1600001")
    r = c.get("/api/v1/hot-topics?limit=100", headers=H)
    assert r.status_code == 200
    d = r.json()
    assert d["total"] == 0, f"真实组织不该有演示话题，实测 {d['total']}"
    assert d["seeded_demo"] is False
    assert d["items"] == []
    assert "不注入演示话题" in d["notice"]


def test_demo_org_hot_topics_still_seeded(c):
    """反向保险：演示组织的演示话题注入**不能**被上面那条守卫误伤。"""
    H, _ = _login(c, "demo", "a1600002")
    d = c.get("/api/v1/hot-topics?limit=5", headers=H).json()
    assert d["total"] > 0
    assert all(x.get("is_demo") is True for x in d["items"])


def test_real_login_db_stats_are_db_derived(c):
    """payload 必须给 DB 派生数，且与库内实数自洽。

    corpus_total 取 DB、stats 取随包 JSON，两者在语料重建后会不等；
    前端拿 JSON 分子除 DB 分母会显示「真实链接 2679/3000」这种假暗示缺链接。
    """
    H, j = _login(c, "real", "a1600003")
    s = j.get("db_stats")
    assert isinstance(s, dict), "real-login 必须返回 db_stats"
    assert s["real_url"] == j["corpus_total"], "真实组织每条都该有真实链接"
    assert 0 < s["deep"] <= s["long"] <= j["corpus_total"]
    # 与列表端点同口径交叉核对
    deep_api = c.get("/api/v1/mentions?limit=1&min_chars=1000", headers=H).json()["total"]
    assert deep_api == s["deep"]


def test_real_monitors_are_snapshot_inactive(c):
    """随包真实语料是**历史快照**，监控必须建成 inactive。

    建成 active 会让调度器（若开启）对 8 个品牌自动重复抽取，把快照悄悄变成实时并放大额度消耗。
    """
    H, _ = _login(c, "real", "a1600004")
    mons = c.get("/api/v1/monitors", headers=H).json()
    rows = mons if isinstance(mons, list) else mons.get("items", [])
    assert len(rows) >= 8
    assert all(m.get("is_active") is False for m in rows), "真实语料监控必须全部 inactive"


def test_prune_covers_realcorpus_sandbox_but_spares_fixed_judge(c):
    """真实沙盒同样有界化；固定评委账号必须豁免。

    真实入口升 C 位后每套约 2679 条，不纳入 prune 就是无界增长。
    """
    from backend.saas import services, routers as R
    from backend.saas.database import SessionLocal
    from backend.saas.models import Organization
    from sqlalchemy import select, func

    assert services._sandbox_slug_re().fullmatch("realcorpus-abcd1234")
    assert services._sandbox_slug_re().fullmatch("judge-dji-abcd1234")
    assert not services._sandbox_slug_re().fullmatch("judge-capital-abcd1234"), "真实客户 Judge Capital 不能被误认"
    assert services._SANDBOX_EMAIL_RE.fullmatch("realjudge+abcd1234@brandradar.demo")

    _login(c, "real", "a1600005")
    db = SessionLocal()
    try:
        n_before = db.execute(select(func.count(Organization.id))
                              .where(Organization.slug == "realcorpus-a1600005")).scalar()
        assert n_before == 1
        services.prune_demo_sandboxes(db, keep=0)
        db.commit()
        n_after = db.execute(select(func.count(Organization.id))
                             .where(Organization.slug == "realcorpus-a1600005")).scalar()
        assert n_after == 0, "真实沙盒必须被 prune 清理"
    finally:
        db.close()


def test_crisis_sparkline_uses_published_dates_not_load_date(c):
    """危机事件迷你趋势线必须按**发布时间**分桶，与事件头同源。

    真实语料落库时 created_at 一律是本次装载时刻，只按 created_at 分桶会把跨越数年的
    真实事件塌成单日假尖峰，而事件头却按真实发布日算「持续 N 天」——同卡两个口径是可见假断言。
    """
    H, _ = _login(c, "real", "a1600006")
    d = c.get("/api/v1/intelligence/events", headers=H).json()
    evs = d.get("items") or d.get("events") or []
    assert evs, "真实语料必须能聚出事件（event_key 为空时按 topics 自动聚类）"
    multi = 0
    for e in evs:
        tl = e.get("timeline") or []
        if len(tl) > 1:
            multi += 1
        # 趋势线日期必须落在事件头声明的起爆/最新区间内
        if tl and e.get("start") and e.get("last"):
            assert tl[0]["date"] >= e["start"], (e.get("key"), tl[0]["date"], e["start"])
            assert tl[-1]["date"] <= e["last"], (e.get("key"), tl[-1]["date"], e["last"])
    assert multi > 0, "真实事件跨多年发布，趋势线不该全部塌成单日"


def test_real_corpus_total_is_read_not_hardcoded():
    """所有对外断言都必须从随包语料现读条数。

    这条锁的是**测试自身的纪律**：语料从 864 重建到 2679 时，
    写死 864 的断言会把一次正常升级判成回归（本项目已真实踩到两次）。
    """
    for p in (ROOT / "tests").glob("test_*.py"):
        t = p.read_text(encoding="utf-8")
        for m in re.finditer(r"==\s*864\b", t):
            raise AssertionError(f"{p.name} 仍写死 864：{t[max(0, m.start()-80):m.end()+20]}")


def test_trend_window_counts_are_explicit(c):
    """趋势图必须自报窗口内/窗口外条数，且与全量自洽。

    真实语料是跨数年的历史快照，近 14 天窗口内只有极少数条。
    只画窗口不说明，评委看到「趋势线贴地 + 总提及 2679」会判成数据自相矛盾。
    """
    H, _ = _login(c, "real", "a1600007")
    a = c.get("/api/v1/analytics?days=14", headers=H).json()
    assert a["window_days"] == 14
    assert a["in_window"] + a["out_of_window"] == a["total"]
    assert sum(d["total"] for d in a["trend"]) == a["in_window"]
    assert a["out_of_window"] > 0, "真实历史快照必有窗口外内容，否则说明分桶又塌回装载日"
    # 前端必须把这两个数写进图注，不能只在 payload 里躺着
    t = (ROOT / "webapp/pages.js").read_text(encoding="utf-8")
    assert "a.out_of_window" in t and "a.in_window" in t, "趋势卡必须显式渲染窗口内外条数"
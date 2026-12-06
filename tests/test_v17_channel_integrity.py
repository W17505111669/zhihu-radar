"""V17 通道完整性闸门：真实语料空间**任何写入口**都不得注入虚构内容。

V16 只给 GET /hot-topics 加了守卫，独立审查（三路 + 逐条证伪）坐实还漏三条写路径，
其中 POST /hot-topics/refresh 的空态 notice 恰好把评委指向那颗按钮 —— 一次点击就翻车。
另含并发死 token、固定评委口令窗口、analytics 分配型入参、危机归簇的品牌/时间边界。

只跑进程内 TestClient 与纯函数：不打公网、不调知乎/大模型、不读 .env。
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _login(c, kind, tag):
    assert re.fullmatch(r"[a-f0-9]{8,32}", tag), tag
    r = c.post(f"/api/v1/auth/{kind}-login?sandbox={tag}")
    assert r.status_code == 200, r.text
    j = r.json()
    return {"Authorization": f"Bearer {j['token']}", "X-Org-Id": str(j["org_id"])}, j


def _count(c, H, path):
    return c.get("/api/v1" + path, headers=H).json()["total"]


# ── 1. 三条写入口：真实空间拒绝虚构，演示空间不受误伤 ──────────────────────────
def test_real_org_hot_refresh_never_seeds_fiction(c):
    """空态 notice 把评委指向「刷新热榜」，这颗按钮必须不灌虚构话题。"""
    H, _ = _login(c, "real", "a1700001")
    before = _count(c, H, "/hot-topics?limit=1")
    r = c.post("/api/v1/hot-topics/refresh", headers=H)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["real_org"] is True and j["demo"] is False and j["count"] == 0
    assert "不注入演示话题" in j["notice"]
    assert _count(c, H, "/hot-topics?limit=1") == before == 0


def test_demo_org_hot_refresh_still_seeds(c):
    """反向保险：演示组织的刷新不能被上面的守卫误伤。

    换源后未配密钥的演示沙盒刷新灌的是**随包真实 hot_list**，所以 demo 必须是 False、
    notice 必须是真实采集声明 —— 一律写 demo=True + 虚构声明等于把真实榜单冒充虚构。
    条数从随包语料现读，不写死某次快照。
    """
    from backend.saas import seed_corpus as SC
    H, _ = _login(c, "demo", "a1700002")
    j = c.post("/api/v1/hot-topics/refresh", headers=H).json()
    assert j["count"] == len(SC.serve_hot_topics())
    # 声明必须点**热榜真用的接口**：hot_list + question_answers。
    # 原来这里断言 == real_corpus.NOTICE，那是 zhihu_search 品牌长文的声明 ——
    # 数据是对的、接口名是错的，等于对评委作错误的来源声明（2026-12-06 修）。
    assert j["demo"] is False and j["notice"] == SC.serve_hot_notice(0, 1)
    assert "hot_list" in j["notice"] and "zhihu_search" not in j["notice"]
    assert not j.get("real_org")
    d = c.get("/api/v1/hot-topics?limit=5", headers=H).json()
    assert d["items"]
    assert all(x["is_demo"] is False and "zhihu.com" in (x["url"] or "") for x in d["items"])


def test_real_org_monitor_run_demo_rejected(c):
    """「运行失败 → 载入演示数据」兜底按钮不得把虚构提及灌进真实组织。"""
    H, _ = _login(c, "real", "a1700003")
    mons = c.get("/api/v1/monitors", headers=H).json()
    rows = mons if isinstance(mons, list) else mons.get("items", [])
    mid = rows[0]["id"]
    before = _count(c, H, "/mentions?limit=1")
    r = c.post(f"/api/v1/monitors/{mid}/run?demo=true", headers=H)
    assert r.status_code == 400
    assert "不注入演示话题" in r.json()["detail"]
    assert _count(c, H, "/mentions?limit=1") == before
    # 无密钥的普通运行同样不得给出「可改用演示数据」的诱导
    r2 = c.post(f"/api/v1/monitors/{mid}/run", headers=H)
    assert r2.status_code == 400 and "可改用演示数据" not in r2.json()["detail"]


def test_demo_org_monitor_run_demo_still_works(c):
    H, _ = _login(c, "demo", "a1700004")
    mons = c.get("/api/v1/monitors", headers=H).json()
    rows = mons if isinstance(mons, list) else mons.get("items", [])
    r = c.post(f"/api/v1/monitors/{rows[0]['id']}/run?demo=true", headers=H)
    assert r.status_code == 200 and r.json()["demo"] is True


def test_real_org_hot_radar_demo_rejected(c):
    """dashboard 的热榜雷达在报错时会静默补发 ?demo=true，真实空间必须拒绝。"""
    H, _ = _login(c, "real", "a1700005")
    r = c.post("/api/v1/hot-radar?demo=true", headers=H)
    assert r.status_code == 400
    assert "不注入演示话题" in r.json()["detail"]
    d = c.get("/api/v1/dashboard", headers=H).json()
    assert d["open_alerts"] == 0, "真实快照不该凭空出现演示告警"


def test_all_fiction_write_paths_guard_real_org():
    """源码级闸门：每个会写虚构内容的路由都必须认真实组织。

    只靠行为用例挡不住**新增**的写入口，这条把「三个入口都有守卫」钉成契约。
    """
    t = (ROOT / "backend/saas/routers.py").read_text(encoding="utf-8")
    for fn in ("def hot_topics_refresh", "def run_monitor", "def hot_radar"):
        i = t.index(fn)
        body = t[i:i + 2600]
        assert "_is_real_org(org)" in body, f"{fn} 缺少真实组织守卫"
    assert t.count("REAL_ORG_NO_DEMO_NOTICE") >= 4, "守卫必须复用同一份口径文案"


# ── 2. 并发死 token / 固定评委口令 ────────────────────────────────────────────
def test_create_token_refuses_none_and_nonpositive():
    """签出 sub='None' 的 token 会让接口 200、下一个请求必然 401。签发处必须 fail-closed。"""
    from backend.saas.auth import create_token
    for bad in (None, 0, -1, "3", 3.0):
        with pytest.raises(ValueError):
            create_token(bad)
    assert create_token(1)


def test_real_login_integrity_fallback_requeries_user():
    """兜底只重查 Organization 会留下未落库的 u（id=None）。必须连 User 一起重查。"""
    t = (ROOT / "backend/saas/routers.py").read_text(encoding="utf-8")
    i = t.index("def real_login(")
    body = t[i:t.index("\n@api.", i + 10)]
    j = body.index("except IntegrityError:")
    fallback = body[j:j + 900]
    assert "select(User).where(User.email == _email)" in fallback, "兜底必须重查 User"
    assert fallback.index("select(User)") < fallback.index('r = {"added": 0'), "重查必须在返回前"


def test_fixed_judge_password_set_in_same_transaction():
    """固定口令必须随建账号同事务落库，不能先随机口令 commit 再另起一段改。"""
    t = (ROOT / "backend/saas/routers.py").read_text(encoding="utf-8")
    assert "fixed_password=JUDGE_PASSWORD" in t
    i = t.index("def _demo_login(")
    body = t[i:t.index("\n# ──", i)]
    assert "_pw = fixed_password or" in body
    assert body.count("hash_password(_pw)") == 2, "新建与复用两条分支都要用同一口令源"


def test_demo_login_route_does_not_expose_fixed_password(c):
    """fixed_password 只能是进程内参数。暴露成查询参数 = 任何人可改掉评委测试账号口令。"""
    schema = c.get("/openapi.json").json()
    params = schema["paths"]["/api/v1/auth/demo-login"]["post"].get("parameters", [])
    assert all(p.get("name") != "fixed_password" for p in params), params


def test_fixed_judge_can_login_with_published_password(c, monkeypatch):
    """预置完成后，交付清单公布的口令必须立刻可用（不是等第二段事务）。"""
    from backend.saas import routers as R
    from backend.saas.config import settings as _s
    monkeypatch.setattr(R.settings, "IS_PROD", True, raising=False)
    R.ensure_fixed_judge()
    r = c.post("/api/v1/auth/login", json={"email": R.JUDGE_EMAIL, "password": R.JUDGE_PASSWORD})
    assert r.status_code == 200, r.text
    assert r.json().get("token")


# ── 3. analytics 分配型入参钳制 ───────────────────────────────────────────────
def test_analytics_days_is_clamped(c):
    """days 直接决定建多少个日桶：不钳制一条 GET 就能把小内存容器打爆。"""
    H, _ = _login(c, "real", "a1700006")
    for raw, want in ((1000000, 90), (0, 1), (-5, 1), (7, 7)):
        a = c.get(f"/api/v1/analytics?days={raw}", headers=H).json()
        assert a["window_days"] == want, (raw, a["window_days"])
        assert len(a["trend"]) == want
        assert a["in_window"] + a["out_of_window"] == a["total"]


# ── 4. 危机归簇的品牌边界与时间窗 ─────────────────────────────────────────────
def test_real_crisis_events_have_brand_and_time_bounds(c):
    """真实语料 8 品牌同库、跨 6 年：一个「危机事件」不能混品牌、不能跨 2191 天。"""
    H, _ = _login(c, "real", "a1700007")
    d = c.get("/api/v1/intelligence/events", headers=H).json()
    evs = d["events"]
    assert evs
    for e in evs:
        if not e["key"].startswith("evt_auto_"):
            continue
        assert e["brand_count"] <= 1, (e["key"], e["brand_count"], e["name"])
        assert e["span_days"] <= 90, (e["key"], e["span_days"])
        assert e["active_days"] <= e["span_days"]
        assert len(e["timeline"]) == e["active_days"]


def test_demo_crisis_events_not_regressed(c):
    """演示组织现在装的是真实 dji 历史快照（event_key 全空），聚类走 evt_auto_* 自动键。

    旧口径「单品牌短跨度 → 切分后仍是原 key（零回归）」已不成立：真实发布跨 2016→2026，
    自动簇**必须**按时间窗切开，否则一个「危机事件」会横跨十年、把无关讨论谎报成同一波发酵。
    所以判据反转为「全是自动键 + 必须出现切分后缀 + 单品牌 + 跨度与时间线自洽」。
    """
    from backend.saas import intelligence as I
    H, _ = _login(c, "demo", "a1700008")
    d = c.get("/api/v1/intelligence/events", headers=H).json()
    evs = d["events"]
    assert evs
    assert d["demo_count"] == 0, "演示组织装的已是真实语料，不得再报虚构行"
    # 接口不提供事件标识 → 只允许自动键，绝不凭空造出「采集侧已判定的事件」
    assert all(re.fullmatch(r"evt_auto_[^#]+(?:#\d+)?", e["key"]) for e in evs), [e["key"] for e in evs]
    assert any("#" in e["key"] for e in evs), "真实历史跨年，自动簇必须被时间窗切开"
    # 跨度上限从产品常量现读；span_days 是**含首尾的天数**，切分判据用的是差值，故 +1
    cap = I._AUTO_MAX_SPAN_DAYS + 1
    for e in evs:
        assert e["brand_count"] <= 1, (e["key"], e["brand_count"], e["name"])
        assert e["span_days"] <= cap, (e["key"], e["span_days"])
        assert e["active_days"] <= e["span_days"]
        assert len(e["timeline"]) == e["active_days"]


def test_crisis_board_only_lists_multi_post_events(c):
    """单条讨论自成一簇时不得叫「危机事件」铺满榜单；两个数都要如实返回。"""
    H, _ = _login(c, "real", "a1700009")
    d = c.get("/api/v1/intelligence/events", headers=H).json()
    assert d["multi_mention_events"] <= d["total_events"]
    assert d["multi_mention_events"] > 0, "真实语料应能聚出多帖事件"
    assert all(e["mention_count"] >= 2 for e in d["events"]), [e["mention_count"] for e in d["events"]]
    assert d["covered_mentions"] == sum(e["mention_count"] for e in d["events"])
    t = (ROOT / "webapp/intel.js").read_text(encoding="utf-8")
    assert "d.multi_mention_events" in t and "多帖事件" in t


# ── 5. 前端：登录互斥 / 快照徽标 / 时间线诚实 ─────────────────────────────────
def test_landing_buttons_share_one_inflight_gate():
    t = (ROOT / "webapp/app.js").read_text(encoding="utf-8")
    assert "let entering = false" in t and "const gate = (on)" in t
    assert t.count("if (entering) return;") == 2, "两个入口都要挡并发"
    assert t.count("gate(true)") == 2 and t.count("gate(false)") == 2


def test_monitors_table_shows_snapshot_state():
    t = (ROOT / "webapp/pages.js").read_text(encoding="utf-8")
    assert "<th>状态</th>" in t
    assert "m.is_active !== false" in t and "已暂停 · 历史快照" in t
    assert "m.last_run_at" in t and "从未运行" in t


def test_sparkline_x_axis_is_time_proportional():
    """等距索引会把六年里零星的几十天画成天天有数据的连续曲线。"""
    t = (ROOT / "webapp/intel.js").read_text(encoding="utf-8")
    assert "(t - t0) / span * (W - 2 * P)" in t
    assert "有数据 " in t and "跨 " in t
    assert "条/日" in t


# ── 6. 评审期保活不得在应用里自请求公网（V18 撤掉 keepwarm 后的反回潮闸门） ────
def test_no_self_ping_keepwarm_in_backend():
    """保活走平台定时扩缩容，不是容器内自打公网。

    自请求会掺进「平台侧真实到达流量」这条最硬的证据里；且缩容到零后进程已没了，
    自请求根本叫不醒它。两条理由都写进 docs/开发日志.md V18，这里钉成契约防回潮。
    """
    assert not (ROOT / "backend/saas/keepwarm.py").exists(), "keepwarm 已撤除，不得回潮"
    hits = [p.relative_to(ROOT).as_posix() for p in (ROOT / "backend").rglob("*.py")
            if "KEEPWARM" in p.read_text(encoding="utf-8", errors="ignore")]
    assert not hits, hits
    main_src = (ROOT / "backend/saas/main.py").read_text(encoding="utf-8")
    i = main_src.index("def _startup()")
    body = main_src[i:main_src.index("_WEBAPP =", i)]
    assert "urlopen" not in body and "requests.get" not in body, "启动路径不得自请求公网"
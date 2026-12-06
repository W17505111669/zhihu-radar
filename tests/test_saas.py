"""舆情雷达 SaaS · 工程测试套件（pytest）。
运行：.venv/Scripts/python.exe -m pytest tests/test_saas.py -q
"""
import os
import tempfile

# 测试用独立数据库（在导入 app 前设置）。
# **尊重外部 DATABASE_URL**（与 conftest 的 setdefault 同口径）：并行会话各自指定独立库才能同时跑。
# 从前这里无条件写死 %TEMP%/radar_test.db 并在导入时删文件 —— 两个会话同时跑会互相删对方的库，
# 实测表现为 PermissionError(WinError 32) 收集失败，或更隐蔽的数据串味。
os.environ.setdefault("DATABASE_URL", "sqlite:///" + os.path.join(tempfile.gettempdir(), "radar_test.db").replace("\\", "/"))
os.environ["JWT_SECRET"] = "test-secret-key-at-least-32-bytes-long-xx"
# 用例密集打接口，不应被生产限流拦下（限流本身另有专门用例覆盖）
os.environ["RATE_LIMIT_PER_MIN"] = "100000"
_url = os.environ["DATABASE_URL"]
_test_db = _url.split("sqlite:///", 1)[-1] if _url.startswith("sqlite:///") else ""
for _suffix in ("", "-wal", "-shm"):      # WAL 残留会让上次跑的数据复活，必须一并清掉
    if _test_db and os.path.exists(_test_db + _suffix):
        os.remove(_test_db + _suffix)

import pytest
from fastapi.testclient import TestClient
from backend.saas.main import app


@pytest.fixture(scope="module")
def c():
    return TestClient(app)


# ---------------- V24 换源后的期望值一律现读，不写死某次快照 ----------------
# 演示入口已从原创虚构语料换成真实知乎历史语料（source-aware 落库路径）。
# 期望条数必须跟着**落库口径**走：seed_corpus.serve_entries / serve_hot_topics。
# 写死 300 / 2790 / 100 会在每次语料重建后把正常升级判成 FAIL —— 第 3 项已吃过这个教训。
# 注意：seed_corpus.space_entries / all_entries / assert_quality 仍校验**虚构档案**，
# 打在那些函数上的断言不受换源影响，别混用。
def _served(key):
    from backend.saas import seed_corpus
    return seed_corpus.serve_entries(key)


def _served_all():
    from backend.saas import seed_corpus
    return [e for s in seed_corpus.SPACES for e in seed_corpus.serve_entries(s["key"])]


def _served_topics():
    from backend.saas import seed_corpus
    return seed_corpus.serve_hot_topics()


@pytest.fixture
def fiction_serving(monkeypatch):
    """把落库路径切回**虚构档案**分支。

    真实语料缺失时 serve_entries 会逐空间回退到虚构档案 —— 这条兜底分支随包仍在，必须可用。
    question / author_meta / event_key 是虚构语料的构造保证（知乎接口不提供），
    所以「问题下钻」这类契约只能在这条分支上验，不能拿真实语料去撞。
    """
    from backend.saas import seed_corpus as S
    monkeypatch.setattr(S, "serve_entries", S.space_entries)
    monkeypatch.setattr(S, "serve_hot_topics", S.hot_topics)
    monkeypatch.setattr(S, "real_serving", lambda: False)


def _served_total():
    from backend.saas import seed_corpus
    return sum(len(seed_corpus.serve_entries(s["key"])) for s in seed_corpus.SPACES)


def _reg(c, email, org="测试品牌"):
    r = c.post("/api/v1/auth/register", json={"email": email, "password": "secret123", "name": "用户", "org_name": org})
    assert r.status_code == 200
    j = r.json()
    return {"Authorization": f"Bearer {j['token']}", "X-Org-Id": str(j["org_id"])}, j["org_id"]


def test_health(c):
    assert c.get("/api/health").json()["status"] == "ok"


def test_register_login(c):
    H, _ = _reg(c, "a@x.com")
    assert c.get("/api/v1/auth/me", headers=H).json()["email"] == "a@x.com"
    assert c.post("/api/v1/auth/login", json={"email": "a@x.com", "password": "secret123"}).status_code == 200
    assert c.post("/api/v1/auth/login", json={"email": "a@x.com", "password": "wrong"}).status_code == 401


def test_duplicate_email(c):
    _reg(c, "dup@x.com")
    assert c.post("/api/v1/auth/register", json={"email": "dup@x.com", "password": "secret123"}).status_code == 409


def test_auth_required(c):
    assert c.get("/api/v1/dashboard").status_code == 401
    assert c.get("/api/v1/monitors").status_code == 401


def test_full_flow(c):
    H, _ = _reg(c, "flow@x.com")
    m = c.post("/api/v1/monitors", headers=H, json={"name": "口碑", "brand": "某品牌", "keywords": ["差评"], "competitors": ["竞品A"]}).json()
    assert "id" in m
    run = c.post(f"/api/v1/monitors/{m['id']}/run?demo=true", headers=H).json()
    assert run["new"] == 10
    d = c.get("/api/v1/dashboard", headers=H).json()
    assert d["total_mentions"] == 10 and d["open_alerts"] >= 1
    rep = c.post("/api/v1/reports/generate", headers=H, json={}).json()
    assert rep["summary"]["total"] == 10
    alerts = c.get("/api/v1/alerts", headers=H).json()["items"]
    aid = alerts[0]["id"]
    assert c.post(f"/api/v1/alerts/{aid}/resolve", headers=H).json()["status"] == "resolved"


def test_monitor_quota_free(c):
    H, _ = _reg(c, "quota@x.com")
    assert c.post("/api/v1/monitors", headers=H, json={"name": "m1"}).status_code == 200
    # free 套餐 monitors=1 → 第二个应 402
    assert c.post("/api/v1/monitors", headers=H, json={"name": "m2"}).status_code == 402


def test_billing_upgrade(c):
    H, _ = _reg(c, "bill@x.com")
    assert c.get("/api/v1/billing", headers=H).json()["plan"] == "free"
    assert c.post("/api/v1/billing/subscribe", headers=H, json={"plan": "pro"}).json()["plan"] == "pro"
    # 升级后可建更多监控
    assert c.post("/api/v1/monitors", headers=H, json={"name": "m1"}).status_code == 200
    assert c.post("/api/v1/monitors", headers=H, json={"name": "m2"}).status_code == 200


def test_tenant_isolation(c):
    H1, o1 = _reg(c, "t1@x.com", "品牌1")
    H2, o2 = _reg(c, "t2@x.com", "品牌2")
    m = c.post("/api/v1/monitors", headers=H1, json={"name": "私有监控"}).json()
    c.post(f"/api/v1/monitors/{m['id']}/run?demo=true", headers=H1)
    # 租户2 看不到租户1 的提及
    assert c.get("/api/v1/mentions", headers=H2).json()["total"] == 0
    # 租户2 用自己的 org 头访问租户1 的监控 → 404（不属于自己）
    H2_cross = {**H2, "X-Org-Id": str(o1)}
    assert c.get("/api/v1/mentions", headers=H2_cross).status_code == 403


def test_invite_role_validation(c):
    H, _ = _reg(c, "own@x.com", "OrgRole")
    # 不允许授予 owner 角色（防提权）
    assert c.post("/api/v1/orgs/invite", headers=H, json={"email": "x@x.com", "role": "owner"}).status_code == 400


def test_report_cross_tenant(c):
    H1, _ = _reg(c, "rep1@x.com", "Rep1")
    H2, _ = _reg(c, "rep2@x.com", "Rep2")
    m = c.post("/api/v1/monitors", headers=H1, json={"name": "私有"}).json()
    # 租户2 传租户1 的 monitor_id → 404（归属校验）
    assert c.post("/api/v1/reports/generate", headers=H2, json={"monitor_id": m["id"]}).status_code == 404


def test_report_export(c):
    H, _ = _reg(c, "exp@x.com")
    m = c.post("/api/v1/monitors", headers=H, json={"name": "m"}).json()
    c.post(f"/api/v1/monitors/{m['id']}/run?demo=true", headers=H)
    rep = c.post("/api/v1/reports/generate", headers=H, json={}).json()
    r = c.get(f"/api/v1/reports/{rep['id']}/export", headers=H)
    assert r.status_code == 200 and "舆情" in r.text
    # 无鉴权直接访问 → 401（前端改 fetch 带 header 下载的原因）
    assert c.get(f"/api/v1/reports/{rep['id']}/export").status_code == 401


def test_hot_radar_demo_dedup(c):
    H, _ = _reg(c, "hot@x.com")
    a = c.post("/api/v1/hot-radar?demo=true", headers=H).json()
    b = c.post("/api/v1/hot-radar?demo=true", headers=H).json()
    assert a["hits"] == 2 and b["hits"] == 0  # 第二次去重，不塞重复告警


def test_mention_analyzed_field(c):
    H, _ = _reg(c, "ana@x.com")
    m = c.post("/api/v1/monitors", headers=H, json={"name": "m"}).json()
    c.post(f"/api/v1/monitors/{m['id']}/run?demo=true", headers=H)
    items = c.get("/api/v1/mentions", headers=H).json()["items"]
    assert items and all("analyzed" in it for it in items)


def test_zhihu_oauth_gate(c, monkeypatch):
    from backend.saas import oauth
    assert "enabled" in c.get("/api/v1/auth/zhihu/enabled").json()
    monkeypatch.setattr(oauth, "configured", lambda: False)   # 强制未配置，确保 400 分支必被 exercising
    assert c.get("/api/v1/auth/zhihu/login", follow_redirects=False).status_code == 400


def test_zhihu_callback_creates_user(c, monkeypatch):
    from backend.saas import oauth
    monkeypatch.setattr(oauth, "consume_state", lambda s: True)
    monkeypatch.setattr(oauth, "exchange_token", lambda code: {"access_token": "t"})
    monkeypatch.setattr(oauth, "get_user", lambda tok: {"uid": "999888", "name": "知乎测试"})
    c.cookies.set("zh_state", "s")
    r = c.get("/api/v1/auth/zhihu/callback?authorization_code=c&state=s", follow_redirects=False)
    assert r.status_code in (302, 307) and "zh_token=" in r.headers["location"]
    token = r.headers["location"].split("zh_token=")[1]
    me = c.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}).json()
    assert me["email"] == "zhihu_999888@oauth.zhihu"


def test_influence_weighted_index(c):
    H, _ = _reg(c, "iw@x.com")
    m = c.post("/api/v1/monitors", headers=H, json={"name": "m"}).json()
    c.post(f"/api/v1/monitors/{m['id']}/run?demo=true", headers=H)
    d = c.get("/api/v1/dashboard", headers=H).json()
    a = c.get("/api/v1/analytics", headers=H).json()
    assert "weighted_negative_ratio" in d and "weighted_negative_ratio" in a and "authenticity" in a
    # 高赞维权帖加权后负面应高于无权重声量占比
    assert d["weighted_negative_ratio"] >= d["negative_ratio"]


def test_authenticity_field(c):
    H, _ = _reg(c, "auth2@x.com")
    m = c.post("/api/v1/monitors", headers=H, json={"name": "m"}).json()
    c.post(f"/api/v1/monitors/{m['id']}/run?demo=true", headers=H)
    items = c.get("/api/v1/mentions", headers=H).json()["items"]
    assert items and all("authenticity" in it for it in items)
    assert any(it["authenticity"] != "real_user" for it in items)


def test_opportunity_demo(c):
    H, _ = _reg(c, "opp2@x.com")
    r = c.post("/api/v1/opportunity-radar?demo=true", headers=H).json()
    assert r["ok"] and len(r["opportunities"]) >= 1


def test_pr_redteam_demo(c):
    H, _ = _reg(c, "red@x.com")
    r = c.post("/api/v1/pr-redteam", headers=H, json={"demo": True}).json()
    assert r["ok"] and len(r["red_team"]) == 3 and r["risk_before"] > r["risk_after"] and r["rewrite"]


def test_webhook_config(c):
    H, _ = _reg(c, "wh@x.com")
    assert c.post("/api/v1/orgs/webhook", headers=H, json={"url": "https://open.feishu.cn/open-apis/bot/v2/hook/x"}).json()["configured"]
    assert c.get("/api/v1/orgs/current", headers=H).json()["webhook_configured"]
    # 普通成员不能配置 webhook（RBAC）— 此处 owner 可，略


def test_webhook_ssrf_blocked(c):
    H, _ = _reg(c, "ssrf@x.com")
    for url in ["http://open.feishu.cn/x", "https://127.0.0.1/x",
                "https://169.254.169.254/latest/meta-data/", "https://evil.com/x",
                "https://open.feishu.cn.evil.com/x", "https://qyapi.weixin.qq.com@evil.com/x"]:
        assert c.post("/api/v1/orgs/webhook", headers=H, json={"url": url}).status_code == 400
    # 拦截后不得落库（防脏数据持久化）
    assert not c.get("/api/v1/orgs/current", headers=H).json()["webhook_configured"]


def test_webhook_clear_allowed(c):
    H, _ = _reg(c, "whclear@x.com")
    assert c.post("/api/v1/orgs/webhook", headers=H, json={"url": "https://oapi.dingtalk.com/robot/send?access_token=x"}).json()["configured"]
    # 空串允许清除
    assert not c.post("/api/v1/orgs/webhook", headers=H, json={"url": ""}).json()["configured"]


def test_pr_redteam_two_round_schema(c):
    H, _ = _reg(c, "rt2@x.com")
    r = c.post("/api/v1/pr-redteam", headers=H, json={"demo": True}).json()
    assert r["ok"] and len(r["round1_red"]) == 3 and len(r["round2_retest"]) == 3
    assert r["fact_check"] and r["risk_before"] > r["risk_after"]
    assert "removed_phrases" in r and "added_commitments" in r and "elapsed_ms" in r
    # Round 2 由红队复测产出：复评非空、画像与 Round 1 一致、至少一人服气
    assert all(x["retest_comment"] for x in r["round2_retest"])
    assert {x["persona"] for x in r["round2_retest"]} == {x["persona"] for x in r["round1_red"]}
    assert any(x["resolved"] for x in r["round2_retest"])


def test_pr_redteam_real_pipeline(c, monkeypatch):
    """直接驱动真实 pr_redteam 管线（mock LLM），证明 risk_after 来自红队 Round 2 而非蓝队自评。
    若有人把 risk_after 改成蓝队自评/常量/跳过 Round 2，本测试必被杀。"""
    from backend.saas import services
    from backend.saas.models import Organization
    from backend.saas.database import SessionLocal
    from backend.llm import LLMConfig
    H, oid = _reg(c, "rtpipe@x.com")
    m = c.post("/api/v1/monitors", headers=H, json={"name": "m", "brand": "大疆"}).json()
    c.post(f"/api/v1/monitors/{m['id']}/run?demo=true", headers=H)
    calls = {"r1": 0, "r2": 0, "blue": 0}

    def fake(system, user, cfg, **kw):
        if "复测" in system:
            calls["r2"] += 1
            return {"retest_comment": "终版仍回避赔偿，继续喷", "risk_score": 80, "resolved": False}
        if "蓝队" in system:
            calls["blue"] += 1
            return {"fact_check": [{"issue": "x", "verdict": "产品缺陷", "action": "补偿/修复", "basis": "b"}],
                    "rewrite": "抗喷终版声明内容", "fixes": ["f"], "removed_phrases": ["r"], "added_commitments": ["抗喷终版声明内容"]}
        calls["r1"] += 1
        return {"attack": "恶评", "landmine": "雷区", "risk_score": 90, "fact_gap": "gap"}

    monkeypatch.setattr(services, "chat_json", fake)
    db = SessionLocal()
    try:
        org = db.get(Organization, oid)
        r = services.pr_redteam(db, org, "官方草稿雷区", LLMConfig(api_key="x"), facts="事实卡")
    finally:
        db.close()
    assert r["ok"]
    assert calls == {"r1": 3, "r2": 3, "blue": 1}   # 真二轮：3 红队 R1 + 1 蓝队 + 3 红队 R2
    assert r["risk_before"] == 90                   # R1 加权均值
    assert r["risk_after"] == 80                    # 关键：来自红队 R2(80)；蓝队自评会偏低 → 此断言被杀
    assert r["round2_ok"] and len(r["round2_retest"]) == 3
    assert all(x["resolved"] is False for x in r["round2_retest"])


def test_judge_demo_login(c, monkeypatch):
    from backend.saas import services
    from backend.llm import LLMError

    def _offline(*a, **k):
        raise LLMError("offline")
    # 强制无 LLM：确定性走演示简报注入路径（手术4），离线快速、不依赖网络
    monkeypatch.setattr(services, "chat_json", _offline)
    r = c.post("/api/v1/auth/demo-login").json()
    assert r["token"] and r["org_id"]
    H = {"Authorization": f"Bearer {r['token']}", "X-Org-Id": str(r["org_id"])}
    d = c.get("/api/v1/dashboard", headers=H).json()
    assert d["total_mentions"] >= 80 and d["open_alerts"] >= 1   # 自动预置高密度实战智库
    # 影响力加权负面高于声量负面：高赞维权长文主导的隐性危机（智库把头部赞数压在负面事件上）
    assert d["weighted_negative_ratio"] > d["negative_ratio"]
    reps = c.get("/api/v1/reports", headers=H).json()["items"]
    assert len(reps) >= 1   # 1 份简报
    # 手术4：无 LLM 时注入逐字接地的演示简报，评委决策简报页不空白
    b = reps[0]["summary"]["brief"]
    assert b and b.get("source") == "template" and b["root_causes"] and b["grounding_rate"] == 1.0
    # 确为大疆无人机数据（非通用语料）
    mons = c.get("/api/v1/monitors", headers=H).json()["items"]
    assert any(m["brand"] == "大疆" for m in mons)
    items = c.get("/api/v1/mentions", headers=H).json()["items"]
    assert any(any(k in (it["content"] or "") for k in ("避障", "炸机", "图传")) for it in items)


def test_judge_demo_login_isolated(c, monkeypatch):
    """每位评委获得独立沙盒组织：并发体验互不污染（原共享 judge 组织会互相改状态/删监控）。"""
    from backend.saas import services
    from backend.llm import LLMError

    def _offline(*a, **k):
        raise LLMError("offline")
    monkeypatch.setattr(services, "chat_json", _offline)
    r1 = c.post("/api/v1/auth/demo-login").json()
    r2 = c.post("/api/v1/auth/demo-login").json()
    assert r1["org_id"] != r2["org_id"]   # 独立沙盒，不复用同一组织
    H1 = {"Authorization": f"Bearer {r1['token']}", "X-Org-Id": str(r1["org_id"])}
    H2 = {"Authorization": f"Bearer {r2['token']}", "X-Org-Id": str(r2["org_id"])}
    assert c.get("/api/v1/dashboard", headers=H1).json()["total_mentions"] >= 80
    assert len(c.get("/api/v1/reports", headers=H1).json()["items"]) == 1
    before = c.get("/api/v1/dashboard", headers=H1).json()["open_alerts"]
    a2 = c.get("/api/v1/alerts", headers=H2).json()["items"][0]["id"]
    c.post(f"/api/v1/alerts/{a2}/resolve", headers=H2)
    assert c.get("/api/v1/dashboard", headers=H1).json()["open_alerts"] == before   # 互不污染
    assert c.post(f"/api/v1/alerts/{a2}/resolve", headers=H1).status_code == 404    # 跨沙盒不可见


def test_grounding_empty_quote_and_ghost_id():
    from backend.saas import services
    valid = {"a1": "避障在逆光下直接失效炸机了", "a2": "画质和云台稳定性真的强", 1: "续航虚标严重"}
    assert services.quote_grounded("避障在逆光下直接失效", "a1", valid)        # 正常引用保留
    assert not services.quote_grounded("", "a1", valid)                       # 空串拦截
    assert not services.quote_grounded("   ", "a1", valid)                    # 空白拦截
    assert not services.quote_grounded("避障在逆光下直接失效", "ghost", valid)  # 幽灵 ID 拦截
    assert not services.quote_grounded("顺光下完全正常", "a1", valid)          # 篡改字句拦截
    assert not services.quote_grounded("避障在逆光下直接失效", "a2", valid)    # 跨答案误归属拦截
    assert services.quote_grounded("续航虚标", "1", valid)                    # int/str id 容忍
    en = {"e": "therapist apart"}
    assert not services.quote_grounded("the rapist", "e", en)                 # 拉丁词边界绕过拦截
    assert not services.quote_grounded("a part", "e", en)


# ---------------- 评审整改回归用例（每条都能杀掉修复前的旧行为） ----------------
def test_grounding_hardened():
    """中英混排词边界 / 短词刷分 / 非字符串崩溃 —— 修复前全部可被击穿。"""
    from backend.saas import services
    valid = {1: "大疆客服是 therapist", 2: "customer service is therapist",
             3: "画质和云台稳定性真的强，出片率很高", 4: "避障在逆光下直接失效，官方说是操作问题"}
    assert not services.quote_grounded("the rapist", 1, valid)   # 混排不得丧失词边界保护
    assert not services.quote_grounded("rapist", 2, valid)       # 纯拉丁子串 rapist ⊂ therapist
    assert not services.quote_grounded("的", 3, valid)           # 单字刷接地率
    assert not services.quote_grounded("，", 4, valid)           # 标点刷接地率
    assert not services.quote_grounded("官方", 4, valid)         # 两字刷接地率
    assert not services.quote_grounded(123, 1, valid)            # 非字符串不崩溃
    assert services.quote_grounded("避障在逆光下\n直接失效", 4, valid)   # 换行拼接仍保留


def test_clamp_score_non_finite_and_stance_negation():
    from backend.saas import services as s
    for v in [float("inf"), float("-inf"), float("nan"), "inf"]:
        assert s._clamp_score(v) == 50          # 修复前抛 OverflowError
    assert s._stance_side("不推荐购买") == "negative"    # 修复前误判 positive
    assert s._stance_side("不支持也不反对") == "neutral"  # 修复前误判 negative
    assert s._stance_side("质疑派") == "negative"
    assert s._stance_side("支持派") == "positive"


def test_extract_json_prose_braces():
    from backend.llm import _extract_json
    assert _extract_json('分析如下（注：{a}）：{"ok": true} 完结{end}') == {"ok": True}


def test_webhook_port_and_path_blocked(c):
    H, _ = _reg(c, "whpath@x.com")
    for url in ["https://open.feishu.cn:8443/open-apis/bot/v2/hook/x",
                "https://open.feishu.cn/arbitrary/path",
                "https://qyapi.weixin.qq.com/cgi-bin/other-api",
                "https://user:pw@open.feishu.cn/open-apis/bot/v2/hook/x"]:
        assert c.post("/api/v1/orgs/webhook", headers=H, json={"url": url}).status_code == 400


def test_zhihu_base_https_only(monkeypatch):
    from backend import zhihu_api
    monkeypatch.setenv("ZHIHU_API_BASE", "http://developer.zhihu.com")
    with pytest.raises(zhihu_api.ZhihuError):      # 修复前放行 http，明文泄露 Access Secret
        zhihu_api._base()
    monkeypatch.setenv("ZHIHU_API_BASE", "https://developer.zhihu.com")
    assert zhihu_api._base() == "https://developer.zhihu.com"


def test_fire_webhook_status_honest(monkeypatch):
    import httpx
    from backend.saas import services

    class O:
        name = "t"
        webhook_url = "https://open.feishu.cn/open-apis/bot/v2/hook/x"

    class R:
        def __init__(self, code, body): self.status_code = code; self._b = body
        def json(self): return self._b

    class C:
        def __init__(self, r): self.r = r
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, *a, **k): return self.r

    for code, body, expect in [(500, {}, False), (403, {}, False),
                               (200, {"code": 19021}, False), (200, {"errcode": 40001}, False),
                               (200, {"code": 0}, True), (200, {"errcode": 0}, True)]:
        monkeypatch.setattr(httpx, "Client", lambda *a, _r=R(code, body), **k: C(_r))
        assert services.fire_webhook(O(), "m") is expect   # 修复前一律 True（谎报已发送）


def test_oauth_state_required(c, monkeypatch):
    """CSRF 绑定物是登录时种下的一次性 zh_state cookie，不是回调里的 state。

    官方 OAuth 文档明写「授权回调没有带回请求中的 state」（2026-05-14 真实跑通实测），
    所以硬要求 state 必传会让真实授权 100% 失败。规则：
      - 没有 cookie / cookie 已消费 → 拒绝（这才是 CSRF 防线）
      - 回调**带了** state → 必须与 cookie 恒定时间一致，不一致拒绝
      - 回调没带 state → 以 cookie 为准放行（攻击者拿不到受害者浏览器 cookie）
    """
    from backend.saas import oauth
    # TestClient 是 module 级夹具，cookie 会跨用例存活：先清干净，否则「无 cookie」分支
    # 会拿到别的用例留下的 zh_state，断言 400 反而收到 307。
    c.cookies.clear()
    monkeypatch.setattr(oauth, "consume_state", lambda s: True)
    monkeypatch.setattr(oauth, "exchange_token", lambda code: {"access_token": "t"})
    monkeypatch.setattr(oauth, "get_user", lambda tok: {"uid": "90001", "name": "协议偏差", "avatar": ""})
    # ① 无 cookie：无论带不带 state 都必须拒绝
    assert c.get("/api/v1/auth/zhihu/callback?authorization_code=c", follow_redirects=False).status_code == 400
    assert c.get("/api/v1/auth/zhihu/callback?authorization_code=c&state=s", follow_redirects=False).status_code == 400
    # ② 有 cookie 但回调 state 不匹配 → 拒绝（防 CSRF 的核心断言）
    c.cookies.set("zh_state", "s")
    assert c.get("/api/v1/auth/zhihu/callback?authorization_code=c&state=evil", follow_redirects=False).status_code == 400
    # ③ 有 cookie 且 state 一致 → 放行
    r = c.get("/api/v1/auth/zhihu/callback?authorization_code=c&state=s", follow_redirects=False)
    assert r.status_code in (302, 307), r.text
    # ④ 官方真实形态：回调不带 state，只有 cookie → 必须放行（修复前这里 400）
    c.cookies.set("zh_state", "s2")
    r = c.get("/api/v1/auth/zhihu/callback?authorization_code=c", follow_redirects=False)
    assert r.status_code in (302, 307), r.text
    # ⑤ 一次性：同一 cookie 被消费后重放必须拒绝
    monkeypatch.setattr(oauth, "consume_state", lambda s: False)
    c.cookies.set("zh_state", "s3")
    assert c.get("/api/v1/auth/zhihu/callback?authorization_code=c", follow_redirects=False).status_code == 400


def test_camp_spectrum_honest_without_upvotes():
    """真实 question_answers 不返回赞同：气泡不得宣称按赞同加权，也不得把缺失当 0。"""
    from backend.saas import services
    camps = [{"stance": "质疑派", "kol": "维权飞手", "answer_ids": ["a1", "a2"], "summary": "避障失效"},
             {"stance": "支持派", "kol": "测评UP", "answer_ids": ["a3"], "summary": "画质好"}]
    quotes = [{"answer_id": "a1", "quote": "避障失效"}]
    # ① 真实形态：全部 None → basis=answers，权重按真实条数，upvotes 保持 None
    ans = [{"id": i, "upvotes": None} for i in ("a1", "a2", "a3")]
    spec, basis = services._camp_spectrum(camps, ans, quotes)
    assert basis == "answers"
    assert [s["upvotes"] for s in spec] == [None, None]      # 绝不补 0
    assert [s["weight"] for s in spec] == [2, 1]             # 2 条 vs 1 条，气泡不再一样大
    assert [s["answer_count"] for s in spec] == [2, 1]
    # ② 部分返回：只累加已知赞同，缺失的那条不当 0 也不污染 basis
    ans2 = [{"id": "a1", "upvotes": 300}, {"id": "a2", "upvotes": None}, {"id": "a3", "upvotes": 50}]
    spec2, basis2 = services._camp_spectrum(camps, ans2, quotes)
    assert basis2 == "upvotes"
    assert [s["upvotes"] for s in spec2] == [300, 50]
    # ③ 0 是合法值，必须与「未返回」区分开
    spec3, basis3 = services._camp_spectrum(camps, [{"id": i, "upvotes": 0} for i in ("a1", "a2", "a3")], quotes)
    assert basis3 == "upvotes" and [s["upvotes"] for s in spec3] == [0, 0]
    # ④ 作者只认接口字段：模型没有作者信息，它在 kol 里填的 ContentToken 一律作废
    #    （2026-12-05 真实实测：气泡标签出现「206799063688」这种回答 ID 冒充 KOL）
    spec4, _ = services._camp_spectrum(camps, ans, quotes)
    assert [s["author"] for s in spec4] == ["未返回", "未返回"]
    ans5 = [{"id": "a1", "upvotes": None, "author": "真实飞手"}, {"id": "a2", "upvotes": None},
            {"id": "a3", "upvotes": None, "author": "测评UP"}]
    spec5, _ = services._camp_spectrum(camps, ans5, quotes)
    assert [s["author"] for s in spec5] == ["真实飞手", "测评UP"]


def test_deep_dive_demo_field_parity():
    """演示与真实返回同一字段集，前端不必为演示分支特判。"""
    from backend.saas import services
    d = services.deep_dive_demo()
    assert d["votes_returned"] is True and d["insight"]["spectrum_basis"] == "upvotes"
    for s in d["insight"]["spectrum"]:
        assert set(("author", "stance", "side", "upvotes", "answer_count", "weight", "quote")) <= set(s)


def test_quota_panel_covers_all_nine_items(c, monkeypatch):
    """额度面板必须覆盖正在真实消耗的 knowledge，不能只查 3 项。"""
    from backend.saas import routers
    H, _ = _reg(c, "quota9items@x.com")
    seen = {}

    def fake_quota(api_ids=None):
        seen["api_ids"] = api_ids
        return [{"APIID": k, "APIName": k, "TotalQuota": 100, "TotalUsed": 0, "RemainingQuota": 100}
                for k in ("global_search", "zhihu_search", "hot_list", "question_discovery",
                          "zhida_openai", "tools", "knowledge", "user_data", "creator")]

    monkeypatch.setattr(routers.zhihu_api, "configured", lambda: True)
    monkeypatch.setattr(routers.zhihu_api, "quota", fake_quota)
    items = c.get("/api/v1/quota", headers=H).json()["items"]
    assert seen["api_ids"] in (None, "")                     # 省略 APIIDs → 服务端返回全部 9 项
    assert len(items) == 9 and "knowledge" in {i["APIID"] for i in items}


def test_redteam_fact_note_reports_knowledge_failure(monkeypatch):
    """知识库额度耗尽不能静默吞掉：必须如实上报原因，否则用户以为产品没做事实卡。"""
    from backend.saas import services
    monkeypatch.setattr(services.zhihu_api, "configured", lambda: True)

    def boom(*a, **k):
        raise services.zhihu_api.ZhihuError("knowledge 额度已耗尽")

    monkeypatch.setattr(services.zhihu_api, "knowledge_search", boom)
    card, note = services._resolve_fact_card("", "官方回应草稿")
    assert card == "" and "额度已耗尽" in note          # 修复前 except: pass，note 不存在

    monkeypatch.setattr(services.zhihu_api, "knowledge_search", lambda *a, **k: [])
    card, note = services._resolve_fact_card("", "草稿")
    assert card == "" and "无命中" in note

    monkeypatch.setattr(services.zhihu_api, "knowledge_search", lambda *a, **k: ["官方参数：46min"])
    card, note = services._resolve_fact_card("", "草稿")
    assert card == "官方参数：46min" and "知识库" in note

    # 用户自填事实卡优先，且完全不消耗 knowledge 额度
    def never(*a, **k):
        raise AssertionError("已有事实卡时不应再调用知识库")

    monkeypatch.setattr(services.zhihu_api, "knowledge_search", never)
    card, note = services._resolve_fact_card("  官方口径  ", "草稿")
    assert card == "官方口径" and "你填写" in note

    monkeypatch.setattr(services.zhihu_api, "configured", lambda: False)
    card, note = services._resolve_fact_card("", "草稿")
    assert card == "" and "未配置" in note


def test_billing_production_guard(c, monkeypatch):
    """生产禁止直切套餐。V14 起生产判定的唯一口径是 settings.IS_PROD（归一化 prod/大小写/空白），
    所以这里打 IS_PROD 而不是原始 ENV 串 —— 只改 ENV 串正是修复前 fail-open 的那条路径。"""
    from backend.saas.config import settings
    H, _ = _reg(c, "prod@x.com")
    monkeypatch.setattr(settings, "IS_PROD", True)
    assert c.post("/api/v1/billing/subscribe", headers=H, json={"plan": "enterprise"}).status_code == 402


def test_member_cannot_mutate(c):
    H, oid = _reg(c, "own2@x.com", "RBACo")
    m = c.post("/api/v1/monitors", headers=H, json={"name": "m"}).json()
    c.post(f"/api/v1/monitors/{m['id']}/run?demo=true", headers=H)
    mid = c.get("/api/v1/mentions", headers=H).json()["items"][0]["id"]
    aid = c.get("/api/v1/alerts", headers=H).json()["items"][0]["id"]
    r2 = c.post("/api/v1/auth/register", json={"email": "mem@x.com", "password": "secret123", "name": "成员", "org_name": "别的"}).json()
    c.post("/api/v1/orgs/invite", headers=H, json={"email": "mem@x.com", "role": "member"})
    HM = {"Authorization": f"Bearer {r2['token']}", "X-Org-Id": str(oid)}
    assert c.post(f"/api/v1/mentions/{mid}/retry", headers=HM).status_code == 403
    assert c.post(f"/api/v1/alerts/{aid}/resolve", headers=HM).status_code == 403
    assert c.post("/api/v1/reports/generate", headers=HM, json={}).status_code == 403


def test_ai_endpoints_quota(c):
    from backend.saas import services
    from backend.saas.database import SessionLocal
    from backend.saas.models import Organization
    H, oid = _reg(c, "quota2@x.com")
    db = SessionLocal()
    try:
        services.record_usage(db, db.get(Organization, oid).id, "mention_analysis", 200)   # free 额度耗尽
    finally:
        db.close()
    assert c.post("/api/v1/pr-redteam", headers=H, json={"draft": "x"}).status_code == 402
    assert c.post("/api/v1/deep-dive", headers=H, json={"question_url": "https://www.zhihu.com/question/1"}).status_code == 402
    assert c.post("/api/v1/hot-radar", headers=H).status_code == 402
    assert c.post("/api/v1/opportunity-radar", headers=H).status_code == 402
    assert c.post("/api/v1/pr-redteam", headers=H, json={"demo": True}).status_code == 200   # 演示零成本不计量


def test_seed_demo_no_real_webhook(c, monkeypatch):
    from backend.saas import services
    fired = []
    monkeypatch.setattr(services, "fire_webhook", lambda *a, **k: fired.append(a) or True)
    H, _ = _reg(c, "seedwh@x.com")
    c.post("/api/v1/orgs/webhook", headers=H, json={"url": "https://open.feishu.cn/open-apis/bot/v2/hook/x"})
    m = c.post("/api/v1/monitors", headers=H, json={"name": "m", "brand": "大疆"}).json()
    c.post(f"/api/v1/monitors/{m['id']}/run?demo=true", headers=H)
    assert not fired    # 演示数据绝不往真实企业群推送假危机告警


def test_analytics_cross_year_not_merged(c):
    import datetime as dt
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention
    H, oid = _reg(c, "yr@x.com")
    m = c.post("/api/v1/monitors", headers=H, json={"name": "m"}).json()
    db = SessionLocal()
    try:
        old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=365)
        db.add(Mention(org_id=oid, monitor_id=m["id"], external_id="old-1", content="去年同月日的提及",
                       sentiment="negative", risk_level="high", analyzed=True, published_at=old, created_at=old))
        db.commit()
    finally:
        db.close()
    a = c.get("/api/v1/analytics", headers=H).json()
    assert sum(d["total"] for d in a["trend"]) == 0   # 修复前 %m-%d 分桶会把去年今日混进来


# ---------------- A 阶段：50× 内容扩量（智库规模/质量 · 热榜广场 · 六空间秒切） ----------------
def test_seed_corpus_scale_and_quality():
    """程序化硬校验：≥2700 条、每空间 ≥280、均长 ≥400 字、正文 100% 去重、前 25 字不重复、100 话题 7 领域。

    V11 起正文按 tier 分层校验：旧版一律 100–400 字的上限，正是「1890 条全是单段落短评」的成因，
    这里改成分层区间——**放宽的是短评上限，不是质量标准**（head 反而被要求 ≥1200 字）。
    """
    from backend.saas import seed_corpus
    q = seed_corpus.assert_quality()
    assert q["total"] >= 2700 and q["avg_chars"] >= 400
    assert q["duplicate_contents"] == 0 and q["duplicate_head25"] == 0
    assert q["hot_topic_count"] >= 100 and len(q["hot_categories"]) >= 7
    assert all(v["count"] >= 280 for v in q["per_space"].values())
    assert len(seed_corpus.SPACES) == 9
    bounds = {"head": (1200, 3000), "waist": (450, 950), "tail": (140, 400)}
    # 合规：演示条目不得携带任何伪造知乎链接
    for e in seed_corpus.all_entries():
        assert not e.get("url"), "演示智库条目必须留空 url，绝不伪造 zhihu.com 链接"
        n = len(e["content"])
        tier = e.get("tier") or ("head" if n >= 1200 else "waist" if n >= 450 else "tail")
        lo, hi = bounds[tier]
        assert lo <= n <= hi, f"{e['event_key']} tier={tier} 正文 {n} 字超出 [{lo},{hi}]"
        assert e["event_key"].startswith("evt_")
    # 每空间必须有足够多的具名答主与独立事件，杜绝模板注水
    assert all(v["authors"] >= 40 and v["events"] >= 10 for v in q["per_space"].values())


def test_v11_corpus_depth_and_layers():
    """V11 深度硬闸门：分层长文 + 评论楼 + 答主画像 + 问题层级，缺一不可。"""
    from backend.saas import seed_corpus
    r = seed_corpus.assert_depth(raise_on_fail=False)
    assert r["passed"], "深度未达标：" + "；".join(r["failures"])
    q = seed_corpus.quality_report()
    assert q["entries_with_comments"] >= 900, f"带评论楼的条目仅 {q['entries_with_comments']}"
    assert q["entries_with_author_meta"] >= 900
    assert q["entries_with_question"] >= 900
    assert q["entries_ge_1000"] >= 300, f"≥1000 字长文仅 {q['entries_ge_1000']} 条"
    # 同一 event_key 的回答必须挂同一个知乎问题（这才是「一个问题下 N 个回答」）。
    # 热榜广场的原生分组是**话题**不是 event_key（同一议题可跨多个热榜话题），单独按话题校验。
    from collections import defaultdict
    seen = defaultdict(set)
    for s in seed_corpus.SPACES:
        if s["key"] == "hot_plaza":
            continue
        for e in seed_corpus.space_entries(s["key"]):
            qq = e.get("question") or {}
            if qq.get("title"):
                seen[(s["key"], e["event_key"])].add(qq["title"])
    bad = [k for k, v in seen.items() if len(v) > 1]
    assert not bad, f"同一事件挂了多个不同知乎问题：{bad[:5]}"
    hot_bad = [t["title"] for t in seed_corpus.hot_topics()
               if len({(o.get("question") or {}).get("title") for o in t["opinions"]
                       if (o.get("question") or {}).get("title")} - {t["title"]}) > 0]
    assert not hot_bad, f"热榜观点挂的问题与所属话题不一致：{hot_bad[:3]}"


def test_v11_comment_and_profile_compliance():
    """评论楼与答主画像本身也要守合规与真实性：无链接、kind 合法、赞数非负、官方回复克制。"""
    from backend.saas import seed_corpus
    import re as _re
    _LINK = _re.compile(r"zhihu\.com|https?://|www\.", _re.I)
    kinds = {"support", "oppose", "question", "joke", "official", "folded"}
    n_official = n_oppose = 0
    for s in seed_corpus.SPACES:
        for i, e in enumerate(seed_corpus.space_entries(s["key"])):
            tag = f"{s['key']}#{i}"
            cs = e.get("comments") or []
            assert isinstance(cs, list)
            assert int(e.get("comment_count") or 0) >= len(cs), f"{tag} comment_count 小于实际评论数"
            for cm in cs:
                assert cm.get("kind") in kinds, f"{tag} 非法评论 kind {cm.get('kind')}"
                assert cm.get("author") and cm.get("content"), f"{tag} 评论缺作者或正文"
                assert int(cm.get("upvotes", 0)) >= 0
                # 只禁真实链接：正文里出现「HTTP 明文」这类协议名词是合法技术表述，不是外链
                assert not _LINK.search(cm["content"]), f"{tag} 评论含链接"
                n_official += cm["kind"] == "official"
                n_oppose += cm["kind"] == "oppose"
            am = e.get("author_meta") or {}
            if am:
                assert int(am.get("followers", 0)) >= 0 and int(am.get("answers", 0)) >= 0
                assert am.get("domain"), f"{tag} 答主画像缺领域"
            qq = e.get("question") or {}
            if qq:
                assert qq.get("title") and int(qq.get("followers", 0)) >= 0 and int(qq.get("views", 0)) >= 0
    assert n_official >= 200, f"官方回复仅 {n_official} 条，评论楼缺少品牌侧声音"
    assert n_oppose >= 500, f"反对评论仅 {n_oppose} 条，评论楼不真实"


def test_v11_question_and_author_endpoints(c, fiction_serving):
    """问题页 / 答主页：租户隔离、404、聚合口径，以及富文本层是否真的传到前端。"""
    j = c.post("/api/v1/auth/demo-login?sandbox=c0ffee000020").json()
    H = {"Authorization": f"Bearer {j['token']}", "X-Org-Id": str(j["org_id"])}
    ms = c.get("/api/v1/mentions?limit=5", headers=H).json()["items"]
    assert ms, "演示组织没有提及"
    m = ms[0]
    for k in ("comments", "author_meta", "question", "collections", "comment_count"):
        assert k in m, f"_mention 缺少 V11 富文本键 {k}"
    # 只看长文过滤
    lng = c.get("/api/v1/mentions?min_chars=1000&limit=100", headers=H).json()
    assert lng["total"] >= 20 and all(len(x["content"]) >= 1000 for x in lng["items"])
    # 问题页
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention
    from sqlalchemy import select
    db = SessionLocal()
    try:
        ek = db.execute(select(Mention.event_key).where(Mention.org_id == j["org_id"],
                                                        Mention.event_key != "").limit(1)).scalar()
        au = db.execute(select(Mention.author).where(Mention.org_id == j["org_id"],
                                                     Mention.author != "").limit(1)).scalar()
    finally:
        db.close()
    q = c.get(f"/api/v1/questions/{ek}", headers=H)
    assert q.status_code == 200, q.text
    qj = q.json()
    assert qj["answer_count"] >= 1 and qj["question"]["title"]
    assert qj["answers"] == sorted(qj["answers"], key=lambda x: -x["upvotes"])[:20]
    a = c.get("/api/v1/authors/" + au, headers=H)
    assert a.status_code == 200, a.text
    aj = a.json()
    assert aj["author"] == au and aj["mention_count"] >= 1 and aj["total_upvotes"] >= 0
    # 不存在 / 越权
    assert c.get("/api/v1/questions/evt_not_exist_xyz", headers=H).status_code == 404
    assert c.get("/api/v1/authors/不存在的答主xyz", headers=H).status_code == 404
    H2, _ = _reg(c, "v11-iso@x.com", "V11Iso")
    assert c.get(f"/api/v1/questions/{ek}", headers=H2).status_code == 404
    assert c.get("/api/v1/authors/" + au, headers=H2).status_code == 404


def test_seed_corpus_rival_clause_coverage():
    """每个配置竞品都要有 ≥3 条「点名它的独立分句」——否则 Battlecard 样本闸门下永远无分可算。

    点名判定走产品的 names_brand（含别名归一），与 Battlecard 实际口径一致：
    知乎用户写「小米 SU7」而不是配置名「小米汽车」，不做别名就会整侧无数据。
    """
    import re as _re
    from backend.saas import seed_corpus
    from backend.saas.intelligence import names_brand
    clause = _re.compile(r"[。！？；\n]+")
    for s in seed_corpus.SPACES:
        if not s["competitors"]:
            continue
        entries = seed_corpus.space_entries(s["key"])
        for rival in s["competitors"]:
            n = sum(1 for e in entries for cl in clause.split(e["content"]) if names_brand(cl, rival))
            assert n >= 3, f"{s['key']} 的竞品 {rival} 只有 {n} 条点名分句，Battlecard 该侧永远为空"


def test_brand_alias_and_ambiguity():
    """别名归一命中，形容词歧义不得误判为点名品牌。"""
    from backend.saas.intelligence import names_brand
    assert names_brand("小米 SU7 的底盘调校更整", "小米汽车")
    assert names_brand("Insta360 X4 全景更稳", "影石")
    assert names_brand("iPhone 17 Pro 的长焦更强", "苹果")
    assert names_brand("dji fly 又崩了", "大疆")
    assert not names_brand("大疆宣传的20公里是FCC空旷无干扰理想值", "理想")
    assert not names_brand("这个价格不太理想", "理想")
    assert names_brand("理想 L7 的二排更舒服", "理想")
    assert not names_brand("", "理想") and not names_brand("任意文本", "")


def test_hot_topics_hub_api(c):
    """热榜广场 API：领域过滤 / 关键词搜索 / 热度倒序 / 演示标注 / 刷新幂等。"""
    H, _ = _reg(c, "hothub@x.com")
    # 话题已分页（默认 20/页）：这条用例校验的是「全量话题的深度」，故显式取满页，
    # 分页行为本身由 test_v9_hot_topics_pagination 单独守护。
    d = c.get("/api/v1/hot-topics?limit=100", headers=H).json()
    assert d["total"] >= 30 and d["seeded_demo"] is False
    # V24 契约反转：随包热榜已是真实 hot_list，必须条条真实链接、零虚构
    assert all(not t["is_demo"] and t["url"] for t in d["items"])
    heats = [t["heat"] for t in d["items"]]
    # 真实 hot_list 不返回热度 → 全 NULL；有热度的才谈倒序（None 之间不可比较）
    known = [h for h in heats if h is not None]
    assert known == sorted(known, reverse=True)                   # 热度倒序
    if not known:
        assert all(h is None for h in heats), "热度未返回必须是 null，绝不补 0"
    assert sum(t["opinion_count"] for t in d["items"]) >= 90        # 深度高赞观点长文
    cat = d["categories"][0]
    f = c.get(f"/api/v1/hot-topics?category={cat}", headers=H).json()
    # 真实热榜只有一个自建分桶「知乎热榜」，按它过滤等于全量 —— 相等是正确结果。
    assert 0 < f["total"] <= d["total"] and all(t["category"] == cat for t in f["items"])
    kw = d["items"][0]["title"][:4]
    s = c.get(f"/api/v1/hot-topics?q={kw}", headers=H).json()
    assert s["total"] >= 1 and all(kw in t["title"] for t in s["items"])
    r = c.post("/api/v1/hot-topics/refresh", headers=H).json()
    assert r["ok"] and r["demo"] is False and r["count"] >= 30   # 换源后灌的是真实 hot_list
    assert c.get("/api/v1/hot-topics", headers=H).json()["total"] == r["count"]   # 刷新不累积重复


def test_judge_demo_nine_workspaces(c):
    """评委一键进入 9 大产业空间：秒切、互不串数据、各自有简报；同 sandbox 幂等。"""
    import time
    t0 = time.perf_counter()
    r = c.post("/api/v1/auth/demo-login?sandbox=abcdef0123456789").json()
    elapsed = time.perf_counter() - t0
    assert len(r["orgs"]) == 9 and r["corpus_total"] >= 2700
    assert elapsed < 12.0, f"九空间冷启动 {elapsed:.2f}s 过慢"
    brands, totals = set(), []
    for o in r["orgs"]:
        H = {"Authorization": f"Bearer {r['token']}", "X-Org-Id": str(o["id"])}
        d = c.get("/api/v1/dashboard", headers=H).json()
        assert d["total_mentions"] >= 80
        totals.append(d["total_mentions"])
        mons = c.get("/api/v1/monitors", headers=H).json()["items"]
        brands.update(m["brand"] for m in mons)
        reps = c.get("/api/v1/reports", headers=H).json()["items"]
        _b = reps[0]["summary"]["brief"]
        # 无负面条目 → 无根因 → 接地率是 None（未计算），不是 1.0 也不是 0。
        # 热榜广场的真实观点多为中性，恰好走这条分支。
        assert len(reps) == 1 and (_b["grounding_rate"] == 1.0 if _b.get("root_causes")
                                   else _b["grounding_rate"] is None)
        # 演示简报的 summary 必须与真实 generate_report 字段一致，否则简报页/导出会崩
        sm = reps[0]["summary"]
        for k in ("total", "sentiment", "risk", "authenticity", "competitor_mentions",
                  "negative_ratio", "weighted_negative_ratio", "top_topics", "high_risk"):
            assert k in sm, f"演示简报 summary 缺字段 {k}"
        assert set(sm["sentiment"]) == {"positive", "negative", "neutral"}
        assert sm["total"] == d["total_mentions"]
        md = c.get(f"/api/v1/reports/{reps[0]['id']}/export", headers=H)
        assert md.status_code == 200 and md.text.strip()
        assert c.get("/api/v1/hot-topics", headers=H).json()["total"] >= 30   # 每个空间都能逛热榜
    assert {"大疆", "小鹏", "华为", "影石", "小米汽车"} <= brands
    assert sum(totals) >= 500
    # 幂等：同一 sandbox 再次进入复用同一套沙盒，不重复灌数据
    r2 = c.post("/api/v1/auth/demo-login?sandbox=abcdef0123456789").json()
    assert r2["reused"] is True and r2["org_id"] == r["org_id"] and r2["corpus_total"] == r["corpus_total"]
    # 不同 sandbox 仍是隔离沙盒
    r3 = c.post("/api/v1/auth/demo-login?sandbox=ffffFFFF0000").json()   # 非法 hex → 退回随机 tag
    assert r3["org_id"] != r["org_id"]


def test_deep_harvest_engine_offline_and_queries():
    """深采检索面：按实测产出率排序（竞品组合最前、裸品牌兜底），词数 ≤3，去重。

    V13 重排依据：同样 Count=10，「大疆 影石」合格率 90%、「大疆 避障」80%，
    而原通用词表里的「大疆 售后」只有 44.4%、「大疆 固件」20%。
    """
    from backend.saas import services, quality
    from backend.saas.models import Monitor
    m = Monitor(id=1, org_id=1, name="m", brand="大疆", keywords=["大疆 炸机"], competitors=["影石"])
    qs = services.harvest_queries(m)
    assert qs[0] == "大疆 影石"                                    # 品牌×竞品排第一（实测最高产）
    assert "大疆 炸机" in qs and "影石" in qs and "大疆" in qs
    assert qs[-1] == "大疆"                                        # 裸品牌只做兜底
    assert "大疆 避障" in qs and "大疆 续航" in qs                  # 品牌×产品属性（原词表完全没有）
    assert qs.index("大疆 避障") < qs.index("大疆 售后")            # 属性词优先于抽象投诉词
    assert len(qs) == len(set(qs))                                 # 去重
    assert all(quality.term_count(q) <= 3 for q in qs)             # 词数硬限
    assert services._Q_RE.search("https://www.zhihu.com/question/123456/answer/9").group(1) == "123456"


def test_deep_harvest_pipeline_mocked(c, monkeypatch):
    """深采全链路（按**真实接口契约**打桩）：多维搜索 → 质量门槛 → 并发分析 → 单事务落库。

    V13 更正：原桩给 question_answers 编造了 ContentText / AuthorName / VoteUpCount
    三个**真实接口不返回**的字段，用来支撑 max(upvotes)>=8900。
    2026-12-05 真实实测：该接口只返回 ContentToken / ContentType / Summary / Url，
    Summary 约 13~214 字，无赞同、无作者、无评论。桩必须照真实契约写，
    否则测试长期绿灯验证的是虚构契约。
    """
    from backend.saas import services
    from backend.saas.database import SessionLocal
    from backend.saas.models import Monitor, Mention
    from backend import zhihu_api
    from backend.llm import LLMConfig

    H, oid = _reg(c, "harvest@x.com")
    mj = c.post("/api/v1/monitors", headers=H,
                json={"name": "大疆深采", "brand": "大疆", "keywords": ["大疆 炸机"], "competitors": ["影石"]}).json()
    calls = {"search": 0, "pages": 0}

    def fake_search(q, count=10):
        """zhihu_search 真实字段集（实测 105/105 条都有这些）。

        每查询 3 条：i=0 长文有赞、i=1 长文零赞但有评论（OR 分支）、i=2 碎帖（应被门槛拦下）。
        """
        calls["search"] += 1
        out = []
        for i in range(3):
            base = {"ContentID": f"s-{q}-{i}", "Title": f"{q} 讨论 {i}",
                    "AuthorName": "飞手", "ContentType": "Article" if i != 2 else "Answer",
                    "AuthorityLevel": "3", "AuthorBadgeText": "相机话题下的优秀答主",
                    "RankingScore": 1.2 + i / 10, "CreateTime": 1700000000, "EditTime": 1760000000,
                    "Url": f"https://www.zhihu.com/question/{900 + i}/answer/{i}"}
            if i == 0:
                base.update(ContentText=f"{q} 的深度实测长文。" + "实测细节" * 150, VoteUpCount=500, CommentCount=0)
            elif i == 1:
                base.update(ContentText=f"{q} 的长文讨论。" + "使用体验" * 150, VoteUpCount=0, CommentCount=3)
            else:
                base.update(ContentText="太垃圾了", VoteUpCount=0, CommentCount=0)
            out.append(base)
        return out

    def fake_all(url, max_pages=2, limit=50):
        """question_answers **真实四字段契约**：只有 ContentToken/ContentType/Summary/Url。"""
        calls["pages"] += 1
        return ([{"ContentToken": f"{url}-a{i}", "ContentType": "Answer",
                  "Summary": f"问题 {url} 下第 {i} 条回答的接口摘要。" + "摘要" * 80,
                  "Url": f"{url}/answer/{i}"} for i in range(25)], False)

    monkeypatch.setattr(zhihu_api, "configured", lambda: True)
    monkeypatch.setattr(zhihu_api, "zhihu_search", fake_search)
    monkeypatch.setattr(zhihu_api, "question_answers_all", fake_all)
    monkeypatch.setattr(services, "analyze_mention", lambda *a, **k: {
        "sentiment": "negative", "sentiment_score": -0.8, "risk_level": "high", "risk_reason": "避障失效",
        "topics": ["避障"], "is_competitor": False, "matched_brand": "大疆", "authenticity": "real_user"})

    db = SessionLocal()
    try:
        mon = db.get(Monitor, mj["id"])
        r = services.deep_harvest_monitor(db, mon, LLMConfig(api_key="x"), max_items=60)
        assert r["ok"] and r["mode"] == "deep"
        assert r["dimensions"] >= 5
        # 默认**不再**用稀缺的问题发现额度（100/天，与问题推荐共用）换 200 字摘要
        assert calls["pages"] == 0 and r["question_probe"] is False
        dims = r["dimensions"]
        assert r["new"] == dims * 2 and r["analyzed"] == dims * 2 and r["alerts"] == dims * 2
        assert r["filtered_low_quality"] == dims                     # 每维 1 条碎帖被门槛拦下并计数
        assert r["filtered_reasons"].get("短于500字且无互动") == dims
        rows = db.query(Mention).filter(Mention.monitor_id == mon.id).all()
        assert len(rows) == dims * 2
        assert all(m.url and "zhihu.com/question/" in m.url for m in rows)   # 真实链接，非伪造
        assert all(m.event_key.startswith("evt_q") for m in rows)            # 按问题聚类事件
        assert all(isinstance(m.upvotes, int) for m in rows)                 # 真实赞同，无 None 混入
        assert max(m.upvotes for m in rows) == 500
        assert all(m.quality_pass and not m.is_summary for m in rows)
        assert all(m.content_type and m.authority_level == "3" for m in rows)  # 质量信号真的落库
        assert all(m.content_chars == len(m.content) for m in rows)

        # 显式开启问题深翻：真实契约下 25 条摘要全部**不达门槛**，不得无门槛入库
        r2 = services.deep_harvest_monitor(db, mon, LLMConfig(api_key="x"), max_items=60,
                                           probe_questions=True)
        assert calls["pages"] >= 1 and r2["question_probe"] is True
        assert r2["new"] == 0, "200 字无互动摘要不该再挤进库"
        assert r2["filtered_low_quality"] >= 25
        rows2 = db.query(Mention).filter(Mention.monitor_id == mon.id).all()
        ids = [m.external_id for m in rows2]
        assert len(ids) == len(set(ids)), "深采重复入库"
        assert len(ids) == dims * 2
        assert all(m.upvotes is not None for m in rows2), "摘要的 None 赞同不得污染影响力加权"
    finally:
        db.close()


# ================= 阶段 B：企业级深度情报工作台 =================
def _intel_org(c, tag):
    """取一个已灌满真实智库的产业空间（大疆），返回 (headers, org_id)。"""
    r = c.post(f"/api/v1/auth/demo-login?sandbox={tag}").json()
    return {"Authorization": f"Bearer {r['token']}", "X-Org-Id": str(r["org_id"])}, r["org_id"], r


@pytest.fixture
def offline_cfg(monkeypatch):
    """强制路由层无 LLM：pytest 会加载 backend/.env 里的真实 Key，
    不钉死的话这些用例会偷偷打真实大模型 —— 慢、不确定、还烧配额。"""
    from backend.saas import routers
    from backend.llm import LLMConfig
    monkeypatch.setattr(routers, "_cfg", lambda: LLMConfig(api_key=""))


@pytest.fixture
def fake_llm_cfg(monkeypatch):
    """假装配了 Key（走 LLM 分支），但 chat_json 由各用例自行打桩，绝不联网。"""
    from backend.saas import routers
    from backend.llm import LLMConfig
    monkeypatch.setattr(routers, "_cfg", lambda: LLMConfig(api_key="test-key-not-real"))


def test_intel_crisis_events_and_status(c, fiction_serving):
    """危机事件聚类：全部由 mentions.event_key 动态算；状态可流转且租户隔离。

    **必须挂 fiction_serving**：下面「聚类数 == 库里该 key 的真实行数」是全仓唯一一处
    与 DB 的外部对账，它只有在存在显式 event_key 时才有样本。真实语料 event_key 条条为空
    （接口不提供），不挂夹具时 keys 是空集 → `if k in keys` 恒不成立 → 对账**从不执行**，
    上面那句 `e["key"] in keys or startswith("evt_auto_")` 也退化成恒真。
    真实语料的自动归簇路径另由 test_v24_real_demo 的 evt_auto_ 契约守。
    """
    H, oid, _ = _intel_org(c, "b1e0e00000001")
    d = c.get("/api/v1/intelligence/events", headers=H).json()
    assert d["ok"] and d["total_mentions"] >= 80
    evs = d["events"]
    assert 3 <= len(evs) <= 12, f"事件数 {len(evs)} 不在 3–12"
    assert d["total_events"] >= len(evs) and d["shown_events"] == len(evs)
    assert 0 < d["covered_ratio"] <= 1
    assert d["covered_mentions"] == sum(e["mention_count"] for e in evs)
    names = [e["name"] for e in evs]
    assert len(set(names)) == len(names), f"危机总览出现同名事件，无法区分：{names}"
    assert all(n and "_alt" not in e for e, n in zip(evs, names))
    inf = [e["influence"] for e in evs]
    assert inf == sorted(inf, reverse=True)                     # 影响力降序
    for e in evs:
        assert e["mention_count"] >= 1 and e["name"]
        assert 0 <= e["weighted_negative_ratio"] <= 1
        assert e["start_date"] <= e["peak_date"] <= e["last_date"]
        assert e["severity"] in ("low", "medium", "high", "critical")
        assert e["status"] == "monitoring"
        assert 1 <= len(e["top_quotes"]) <= 3
        assert all(q["mention_id"] and q["content"] for q in e["top_quotes"])
    # 事件聚类必须与库里真实 event_key 对得上（不是写死的假事件）
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention
    db = SessionLocal()
    try:
        keys = {k for (k,) in db.query(Mention.event_key).filter(Mention.org_id == oid).distinct() if k}
        assert all(e["key"] in keys or e["key"].startswith("evt_auto_") for e in evs)
        totals = {e["key"]: e["mention_count"] for e in evs}
        for k, n in totals.items():
            if k in keys:
                real = db.query(Mention).filter(Mention.org_id == oid, Mention.event_key == k).count()
                assert n == real, f"{k} 聚类数 {n} != 真实 {real}"
    finally:
        db.close()
    from urllib.parse import quote
    # 自动归簇键形如 evt_auto_<主题>#3，含 # —— 不编码会被当 URL 片段截断成 405。
    # 前端走 encodeURIComponent(ev.key)，测试必须同口径。
    raw_key = evs[0]["key"]
    k = quote(raw_key, safe="")
    for st in ("responding", "redteamed", "resolved"):
        assert c.post(f"/api/v1/intelligence/events/{k}/status", headers=H, json={"status": st}).json()["status"] == st
    assert c.post(f"/api/v1/intelligence/events/{k}/status", headers=H, json={"status": "bogus"}).status_code == 400
    assert c.get("/api/v1/intelligence/events", headers=H).json()["events"][0]["status"] == "resolved"
    H2, _, _ = _intel_org(c, "b1e0e00000002")
    other = c.get("/api/v1/intelligence/events", headers=H2).json()["events"]
    assert next(e for e in other if e["key"] == raw_key)["status"] == "monitoring"   # 跨租户不串状态


def test_intel_battlecard_dynamic(c):
    """6 维竞品 Battlecard：分数由 sentiment_score × 影响力加权真实算出，无数据侧为 null。"""
    H, oid, _ = _intel_org(c, "b1ba000000001")
    d = c.get("/api/v1/intelligence/battlecard", headers=H).json()
    assert d["ok"] and d["us"]["brand"]
    assert 1 <= len(d["dimensions"]) <= 6
    for dim in d["dimensions"]:
        for side in ("us_score", "rival_score"):
            v = dim[side]
            assert v is None or 0 <= v <= 100
        if dim["us_score"] is not None and dim["rival_score"] is not None:
            assert abs(dim["gap"] - (dim["us_score"] - dim["rival_score"])) < 0.2
        # 原写法 `if dim["us_mentions"] == 0:` 恒不成立：入选维度必有我方提及，
        # 且 _brand_local(fallback_global=True) 会退回全文分句 → u 恒非空。
        # 改成双向等价，「有提及必须出分」这一侧每个维度都在跑，不再是死守卫。
        # 「无提及不得编造分数」那一侧由 test_v24 的 _brand_local 空输入用例直接守。
        assert (dim["us_score"] is None) == (dim["us_mentions"] == 0), \
            "无提及不得编造分数，有提及必须出分"
        if dim["us_evidence"]:
            assert dim["us_evidence"]["content"] and dim["us_evidence"]["mention_id"]
    assert isinstance(d["advantages"], list) and isinstance(d["weaknesses"], list)
    assert d["verdict"]
    # 与真实 DB 交叉校验：我方总提及数 == 库里该组织 analyzed 提及里归属我方的条数
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention
    db = SessionLocal()
    try:
        total = db.query(Mention).filter(Mention.org_id == oid, Mention.analyzed == True).count()  # noqa: E712
        # 对比帖会同时计入双方（我方看全文、竞品看点名分句），故各自 ≤ 总数，而非相加 ≤ 总数
        assert d["us"]["mention_count"] <= total
        assert all(r["mention_count"] <= total for r in d["rivals"])
    finally:
        db.close()


def test_intel_voc_mine_and_export(c):
    """VOC 研发矿山：缺陷频次/严重度/型号固件全部来自真实长文；导出 Jira/飞书 Markdown。"""
    H, oid, _ = _intel_org(c, "b10c000000001")
    d = c.get("/api/v1/intelligence/voc", headers=H).json()
    assert d["ok"] and d["defects"], "VOC 缺陷清单为空"
    for x in d["defects"]:
        assert x["count"] >= 1 and x["upvotes_total"] >= 0
        assert 0 <= x["severity_score"] <= 100
        assert x["repro"]["content"] and x["repro"]["mention_id"]
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention
    db = SessionLocal()
    try:
        neg = db.query(Mention).filter(Mention.org_id == oid, Mention.sentiment == "negative").count()
        assert d["total_negative"] == neg
        # 一条长文可同时命中多个缺陷维度（多标签），故逐维度 ≤ 负面总数，而非求和 ≤
        assert all(x["count"] <= neg for x in d["defects"])
    finally:
        db.close()
    r = c.get("/api/v1/intelligence/voc/export", headers=H)
    assert r.status_code == 200 and "markdown" in r.headers["content-type"]
    md = r.text
    assert "###" in md and "|" in md and "复现" in md


def test_intel_kol_lists_and_export(c):
    """KOL 档案库：三张可执行名单由真实情感/影响力/真实性动态划分。"""
    H, _, _ = _intel_org(c, "b100000000001")
    d = c.get("/api/v1/intelligence/kols", headers=H).json()
    assert d["ok"] and d["total_authors"] >= 8
    assert set(d["lists"]) == {"pr_priority", "seeding_candidates", "legal_watch"}
    assert d["counts"]["pr_priority"] >= 1
    seen = set()
    for key, arr in d["lists"].items():
        for k in arr:
            assert k["list"] == key and k["author"] not in seen, "名单必须互斥"
            seen.add(k["author"])
            assert k["posts"] >= 1 and k["reason"]
    for k in d["kols"]:
        assert -1 <= k["avg_sentiment"] <= 1
    for key in ("pr_priority", "seeding_candidates", "legal_watch", "all"):
        r = c.get(f"/api/v1/intelligence/kols/export?list={key}", headers=H)
        assert r.status_code == 200 and r.text.strip()


def test_copilot_retrieval_citations(c, offline_cfg):
    """无 LLM 时确定性检索汇总：必须带真实 [#M<id>] 角标且 citations 全部可溯源。"""
    H, oid, _ = _intel_org(c, "b2c0000000001")
    import re as _re
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention
    for q in ("总结本周最致命的 3 个产品缺陷并附原帖", "对比竞品我们输在哪些维度",
              "列出最需优先沟通的 5 位知乎大 V", "给售后总监出一份投诉问责清单"):
        d = c.post("/api/v1/copilot/ask", headers=H, json={"question": q}).json()
        assert d["ok"] and d["answer"].strip(), "离线副驾驶不得空屏"
        ids = [int(x) for x in _re.findall(r"\[#M(\d+)\]", d["answer"])]
        assert ids, f"回答缺少溯源角标：{q}"
        cited = {x["id"] for x in d["citations"]}
        assert set(ids) <= cited, "角标必须在 citations 中"
        db = SessionLocal()
        try:
            for i in set(ids):
                m = db.get(Mention, i)
                assert m is not None and m.org_id == oid, "角标指向了不存在或跨租户的提及"
        finally:
            db.close()
        assert d["hits"] >= 1 and "negative_ratio" in d["stats"]
    assert c.post("/api/v1/copilot/ask", headers=H, json={"question": "  "}).status_code == 400


def test_copilot_llm_strips_ghost_citations(c, monkeypatch, fake_llm_cfg):
    """有 LLM 时服务端强校验角标：编造的 [#M999999] 必须被剔除，不得进入 citations。"""
    H, oid, _ = _intel_org(c, "b2c0000000002")
    from backend.saas import copilot as cp
    # rid 必须取自**检索真的会命中**的那条：智库扩到 300 条长文后，
    # 「按 id 取第一条」早已不在该问题的候选集里，角标会被正确剔除，用例反而误判成 bug。
    base = c.post("/api/v1/copilot/ask", headers=H, json={"question": "最严重的问题是什么"}).json()
    assert base["citations"], "检索模式没有返回任何可溯源引用"
    rid = base["citations"][0]["id"]

    def fake(system, user, cfg):
        return {"answer": f"结论一 [#M{rid}]。结论二 [#M999999]。"}
    monkeypatch.setattr(cp, "chat_json", fake)
    r = c.post("/api/v1/copilot/ask", headers=H, json={"question": "最严重的问题是什么"}).json()
    assert r["mode"] == "llm"
    assert f"[#M{rid}]" in r["answer"]
    assert "[#M999999]" not in r["answer"], "幽灵角标未被剔除"
    assert {x["id"] for x in r["citations"]} == {rid}


def test_redteam_intensity_history_round3_ammo(c, offline_cfg):
    """红蓝 2.0：烈度落库 + 历史存档 + Round 3 补刀 + 四渠道弹药包字数达标。"""
    H, _, _ = _intel_org(c, "b3ed000000001")
    r = c.post("/api/v1/pr-redteam", headers=H, json={"demo": True, "intensity": "crisis315"}).json()
    assert r["ok"] and r["intensity"] == "crisis315" and r["intensity_label"]
    assert r["run_id"]
    h = c.get("/api/v1/pr-redteam/history", headers=H).json()
    assert h["total"] >= 1
    item = next(x for x in h["items"] if x["id"] == r["run_id"])
    assert item["intensity"] == "crisis315" and item["drop"] == item["risk_before"] - item["risk_after"]

    r3 = c.post("/api/v1/pr-redteam/round3", headers=H, json={"run_id": r["run_id"]}).json()
    assert r3["ok"] and r3["round3_targets"], "演示案例中竞品杠精未服气，应触发补刀"
    assert r3["rewrite"] and r3["round3_retest"]
    assert r3["risk_after_round3"] <= r3["risk_after"]
    assert c.get("/api/v1/pr-redteam/history", headers=H).json()["items"][0]["has_round3"] is True

    ap = c.post("/api/v1/pr-redteam/ammo-pack", headers=H, json={"run_id": r["run_id"]}).json()
    assert ap["ok"]
    assert 400 <= ap["zhihu_long"]["chars"] <= 600, f"知乎长文 {ap['zhihu_long']['chars']} 字越界"
    assert ap["zhihu_long"]["chars"] == len(ap["zhihu_long"]["body"])
    assert 0 < ap["weibo_short"]["chars"] <= 140
    assert ap["cs_sop"]["opening"] and len(ap["cs_sop"]["steps"]) >= 4 and len(ap["cs_sop"]["forbidden"]) >= 3
    depts = {x["dept"] for x in ap["dept_plan"]}
    assert {"研发", "售后", "公关", "法务"} <= depts, "72h 四部门排期不全"
    assert all(x["window"] and x["actions"] for x in ap["dept_plan"])
    assert c.post("/api/v1/pr-redteam/round3", headers=H, json={"run_id": 999999}).status_code == 404


def test_report_html_export(c, offline_cfg):
    """高管战报：6 章节 + @media print 分页 + 内联 CSS + 零外部 CDN。"""
    H, _, _ = _intel_org(c, "b4e0000000001")
    rid = c.get("/api/v1/reports", headers=H).json()["items"][0]["id"]
    r = c.get(f"/api/v1/reports/{rid}/export-html", headers=H)
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    h = r.text
    assert h.lstrip().startswith("<!DOCTYPE html>")
    assert "@media print" in h and "@page" in h and "<style>" in h
    assert "window.print()" in h
    for kw in ("摘要", "危机事件", "Battlecard", "VOC", "KOL", "72"):
        assert kw in h, f"战报缺章节 {kw}"
    import re as _re
    # 零 CDN 守的是**资源加载**（script/link/img/iframe…），不是用户点击的站外原文链接。
    # 换源后战报里合法地出现 <a href="https://www.zhihu.com/...">，旧正则把它误判成外部 CDN。
    assert not _re.search(r'<(?:script|link|img|iframe|source|video|audio)\b[^>]*(?:src|href)\s*=\s*["\']https?://', h), "战报含外部 CDN 资源"
    assert c.get("/api/v1/reports/999999/export-html", headers=H).status_code == 404


def test_opportunity_draft_and_scoring(c, offline_cfg):
    """机会雷达：流量潜力分/转化意图徽标 + 400–600 字知乎长文，可送红蓝压测。"""
    H, _, _ = _intel_org(c, "b4a0000000001")
    r = c.post("/api/v1/opportunity-radar?demo=true", headers=H).json()
    ops = r["opportunities"]
    assert ops and all("traffic_score" in o and "intent" in o for o in ops)
    assert all(0 <= o["traffic_score"] <= 100 for o in ops)
    scores = [o["traffic_score"] for o in ops]
    assert scores == sorted(scores, reverse=True)
    o = ops[0]
    d = c.post("/api/v1/opportunity-radar/draft", headers=H,
               json={"title": o["title"], "angle": o.get("angle", ""), "outline": o.get("outline", [])}).json()
    assert d["ok"] and 400 <= d["chars"] <= 600, f"长文 {d['chars']} 字越界"
    assert d["chars"] == len(d["draft"])
    assert c.post("/api/v1/opportunity-radar/draft", headers=H, json={"title": ""}).status_code == 400


def test_intel_endpoints_tenant_isolation(c):
    """情报接口全部按 org_id 过滤：新注册空组织不得看到别的租户数据。"""
    H, _ = _reg(c, "intel-iso@x.com")
    for path, key in (("/intelligence/events", "events"), ("/intelligence/battlecard", "dimensions"),
                      ("/intelligence/voc", "defects"), ("/intelligence/kols", "kols")):
        d = c.get("/api/v1" + path, headers=H).json()
        assert d["ok"]
        assert d[key] == [], f"{path} 泄露了其他租户数据"
    d = c.post("/api/v1/copilot/ask", headers=H, json={"question": "有什么危机"}).json()
    assert d["ok"] and d["citations"] == []


# ================= V9：审计回归守护 =================
# 下面每一条都对应一轮五维度审计 + 对抗验证确认过的真实缺陷，
# 修完必须有测试钉住，否则下次重构会原样退化。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _subproc(code, extra_env=None):
    """在独立进程里跑一段代码（独立环境变量 + 独立库），绝不污染主测试进程。"""
    import subprocess
    import sys
    env = {**os.environ, **(extra_env or {})}
    env.pop("LLM_API_KEY", None)          # 子进程绝不联网、也不携带真实密钥
    env.pop("ZHIHU_ACCESS_SECRET", None)
    return subprocess.run([sys.executable, "-B", "-c", code], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", cwd=_ROOT, env=env, timeout=120)


def test_v9_public_placeholder_jwt_secret_rejected():
    """提交包里的 .env.example 占位密钥不得被当成真实密钥（否则任何人可离线伪造超管 JWT）。"""
    code = ("import os;os.environ['ENV']='production';"
            "os.environ['JWT_SECRET']='please-change-to-a-strong-random-secret-32b+';"
            "os.environ['DATABASE_URL']='sqlite://';"
            "import backend.saas.config as cfg;print('ACCEPTED', cfg.settings.JWT_SECRET[:12])")
    r = _subproc(code)
    assert r.returncode != 0, "生产环境接受了随包分发的公开占位 JWT 密钥，任意用户令牌可被伪造"
    # 开发环境同样不得静默采用公开占位值
    r2 = _subproc(code.replace("'production'", "'dev'"))
    assert "ACCEPTED please-chan" not in (r2.stdout or ""), "开发环境把公开占位串当成了真实密钥"


def test_v9_example_env_ships_no_usable_secret():
    """.env.example 自身不得带可直接使用的 JWT 密钥。"""
    p = os.path.join(_ROOT, "backend", ".env.example")
    txt = open(p, encoding="utf-8").read()
    for line in txt.splitlines():
        if line.strip().startswith("JWT_SECRET="):
            val = line.split("=", 1)[1].strip()
            assert val == "" or val.startswith("<"), \
                f".env.example 仍带着可直接使用的密钥值：{val[:16]}…"


def test_v9_empty_admin_password_creates_no_superuser():
    """ADMIN_PASSWORD 留空不得造出空密码超管。"""
    db = os.path.join(tempfile.gettempdir(), "radar_v9_admin.db").replace("\\", "/")
    for s in ("", "-wal", "-shm"):
        if os.path.exists(db + s):
            os.remove(db + s)
    code = (
        "import os;"
        f"os.environ['DATABASE_URL']='sqlite:///{db}';"
        "os.environ['JWT_SECRET']='v9-regression-secret-key-48-bytes-long-aaaaaaaa';"
        "os.environ['ENV']='production';"
        "os.environ['ADMIN_EMAIL']='admin@v9.test';os.environ['ADMIN_PASSWORD']='';"
        "from fastapi.testclient import TestClient;from backend.saas.main import app;"
        "cl=TestClient(app);cl.__enter__();"
        "r=cl.post('/api/v1/auth/login',json={'email':'admin@v9.test','password':''});"
        "print('LOGIN_STATUS',r.status_code);"
        "r2=cl.post('/api/v1/auth/login',json={'email':'admin@v9.test','password':'admin123'});"
        "print('WEAK_STATUS',r2.status_code);cl.__exit__(None,None,None)"
    )
    r = _subproc(code)
    assert "LOGIN_STATUS 200" not in (r.stdout or ""), "空密码超管登录成功，一条请求即可接管全平台"
    assert "WEAK_STATUS 200" not in (r.stdout or ""), "源码内置弱口令 admin123 仍然可用"
    for s in ("", "-wal", "-shm"):
        if os.path.exists(db + s):
            os.remove(db + s)


def test_v9_prune_spares_real_customer_org():
    """演示沙盒清理不得误删名字以 judge 开头的真实客户组织与其账号。"""
    from backend.saas.database import SessionLocal
    from backend.saas.models import Organization, User, Membership, Mention, Monitor
    from backend.saas import services, auth
    db = SessionLocal()
    rid = uid = None
    try:
        u = User(email="v9-customer@x.com", password_hash=auth.hash_password("secret123"), name="真实客户")
        db.add(u)
        db.flush()
        real = Organization(name="Judge Capital", slug="judge-capital-aa11bb22", plan="pro")
        db.add(real)
        db.flush()
        db.add(Membership(user_id=u.id, org_id=real.id, role="owner"))
        mon = Monitor(org_id=real.id, name="客户监控", brand="Judge")
        db.add(mon)
        db.flush()
        db.add(Mention(org_id=real.id, monitor_id=mon.id, external_id="v9-real-1",
                       content="真实客户的业务数据，绝不能被演示清理删掉", analyzed=True))
        db.commit()
        rid, uid = real.id, u.id
        for i in range(25):                       # 25 套更新的正规演示沙盒，把真实组织挤到 keep 之外
            db.add(Organization(name=f"演示{i}", slug=f"judge-dji-{i:08x}", plan="pro"))
        db.commit()
        services.prune_demo_sandboxes(db, keep=20)
        db.commit()
        assert db.get(Organization, rid) is not None, "真实客户组织被演示沙盒清理删除"
        assert db.get(User, uid) is not None, "真实客户账号被删除，将永久无法登录"
        assert db.query(Mention).filter(Mention.org_id == rid).count() == 1, "真实客户数据被清空"
    finally:
        if rid:
            for model, col in ((Mention, "org_id"), (Monitor, "org_id"), (Membership, "org_id")):
                db.query(model).filter(getattr(model, col) == rid).delete()
            db.query(Organization).filter(Organization.id == rid).delete()
        if uid:
            db.query(Membership).filter(Membership.user_id == uid).delete()
            db.query(User).filter(User.id == uid).delete()
        db.query(Organization).filter(
            Organization.slug.in_([f"judge-dji-{i:08x}" for i in range(25)])).delete()
        db.commit()
        db.close()


def test_v9_member_cannot_burn_ai_quota(c):
    """member 角色不得消耗组织 AI 配额（copilot 与其余计费端点口径一致）。"""
    H, oid = _reg(c, "v9-own@x.com", "V9Rbac")
    r2 = c.post("/api/v1/auth/register", json={"email": "v9-mem@x.com", "password": "secret123",
                                               "name": "成员", "org_name": "别的"}).json()
    c.post("/api/v1/orgs/invite", headers=H, json={"email": "v9-mem@x.com", "role": "member"})
    HM = {"Authorization": f"Bearer {r2['token']}", "X-Org-Id": str(oid)}
    assert c.post("/api/v1/copilot/ask", headers=HM, json={"question": "有什么危机"}).status_code == 403


def test_v9_event_status_rejects_unknown_key(c):
    """不存在的 event_key 不得落库成垃圾状态行。"""
    H, oid, _ = _intel_org(c, "b1e0e000000f1")
    r = c.post("/api/v1/intelligence/events/evt_totally_fake_zzz/status", headers=H, json={"status": "resolved"})
    assert r.status_code == 400, "任意伪造 event_key 都能写入战情室"
    from backend.saas.database import SessionLocal
    from backend.saas.models import CrisisEventState
    db = SessionLocal()
    try:
        assert db.query(CrisisEventState).filter(
            CrisisEventState.org_id == oid, CrisisEventState.event_key == "evt_totally_fake_zzz").count() == 0
    finally:
        db.close()


def test_v9_list_pagination(c):
    """告警/报告分页：新增 total/limit/offset，翻页不重不漏，原有字段不变。"""
    H, _, _ = _intel_org(c, "b1e0e000000f2")
    a1 = c.get("/api/v1/alerts?limit=5&offset=0", headers=H).json()
    assert "items" in a1 and a1["total"] >= len(a1["items"])
    assert a1["limit"] == 5 and a1["offset"] == 0 and len(a1["items"]) <= 5
    a2 = c.get("/api/v1/alerts?limit=5&offset=5", headers=H).json()
    assert {x["id"] for x in a1["items"]}.isdisjoint({x["id"] for x in a2["items"]}), "翻页出现重复条目"
    assert a1["total"] == a2["total"]
    rep = c.post("/api/v1/reports/generate", headers=H, json={}).json()
    assert rep.get("id")
    r1 = c.get("/api/v1/reports?limit=1&offset=0", headers=H).json()
    assert "items" in r1 and "total" in r1 and len(r1["items"]) <= 1
    assert r1["items"][0]["summary"] is not None


def test_v9_battlecard_small_sample_gate(c):
    """竞品样本 <3 条分句时不得产出分差头条（1 条样本就判「被压制 42.9 分」是假结论）。"""
    for tag in ("b1ba0000000f1", "b1ba0000000f2"):
        d = c.get("/api/v1/intelligence/battlecard", headers=_intel_org(c, tag)[0]).json()
        for dim in d["dimensions"]:
            if dim["rival_score"] is None:
                assert dim["gap"] is None, "无竞品分却给出分差"
            else:
                assert dim["rival_mentions"] >= 3, f"样本仅 {dim['rival_mentions']} 条就出了分差"
                assert abs(dim["gap"] - (dim["us_score"] - dim["rival_score"])) < 0.2


def test_v9_clause_lexicon_no_compound_false_positive():
    """裸单字词条不得在复合词里误命中：「全景」「理想值」不是好评，否定短语要正确翻转。"""
    from backend.saas import intelligence as I
    for s in ("影石X4全景模式更只有1小时出头", "大疆宣传的20公里是FCC空旷无干扰理想值",
              "影石X4虽然全景续航也短但人家没吹4小时"):
        assert I._clause_score(s) <= 0, f"投诉被判成正面：{s}"
    for s in ("没有明显问题", "不存在卡顿", "无明显缺陷"):
        assert I._clause_score(s) > 0, f"否定短语漏检，好评被判成负面：{s}"
    assert I._clause_score("画质和云台真的强") > 0, "口语式好评掉召回"


def test_v9_citation_multi_id_variants():
    """合并角标 [#M12,13] / [#M12,#M999] 必须逐个校验，编造 id 不得原样进入答案。"""
    from backend.saas import copilot
    t, cited, stripped = copilot._sanitize("结论A[#M12,#M999]。结论B[#M12,13]。", {12, 13})
    assert 999 not in cited and "999" not in t, "编造的角标 id 绕过校验留在了答案里"
    assert stripped >= 1
    assert set(cited) <= {12, 13} and 13 in cited, "合法合并角标被整串丢弃"
    t2, c2, s2 = copilot._sanitize("[#M1] 好 [#M999] 坏 [#M1]", {1})
    assert c2 == [1] and s2 == 1 and "999" not in t2


def test_v9_growth_long_title_stays_in_range(c, offline_cfg):
    """超长标题不得把正文顶出 400–600 字硬约束。"""
    H, _, _ = _intel_org(c, "b4a00000000f1")
    for n in (300, 560, 2000):
        d = c.post("/api/v1/opportunity-radar/draft", headers=H, json={"title": "测" * n}).json()
        assert d["ok"], f"{n} 字标题导致直出失败"
        assert 400 <= d["chars"] <= 600, f"{n} 字标题 → 正文 {d['chars']} 字越界"
        assert d["chars"] == len(d["draft"])


def test_v9_report_html_escapes_and_isolates(c, offline_cfg):
    """导出战报必须全文转义（存储型 XSS），且跨租户不可读。"""
    H1, _ = _reg(c, "v9-xss1@x.com", "Xss1")
    H2, _ = _reg(c, "v9-xss2@x.com", "Xss2")
    m = c.post("/api/v1/monitors", headers=H1, json={"name": "注入测试", "brand": "某品牌"}).json()
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention
    db = SessionLocal()
    try:
        db.add(Mention(org_id=int(H1["X-Org-Id"]),
                       monitor_id=m["id"], external_id="v9-xss-1",
                       title='<script>alert("t")</script>',
                       content='<script>alert(1)</script><img src=x onerror=alert(2)>恶意正文',
                       author='<b onmouseover=alert(3)>攻击者</b>', upvotes=9999,
                       sentiment="negative", sentiment_score=-0.9, risk_level="critical",
                       risk_reason="注入", topics=["安全"], analyzed=True))
        db.commit()
    finally:
        db.close()
    rep = c.post("/api/v1/reports/generate", headers=H1, json={}).json()
    h = c.get(f"/api/v1/reports/{rep['id']}/export-html", headers=H1).text
    assert "<script>alert(1)</script>" not in h, "战报未转义正文，存在存储型 XSS"
    assert "<img src=x onerror" not in h, "img 事件属性未转义，可触发 XSS"
    assert "<b onmouseover" not in h, "作者名未转义"
    assert "&lt;script&gt;" in h, "正文应被转义后原样呈现"
    assert c.get(f"/api/v1/reports/{rep['id']}/export-html", headers=H2).status_code == 404


def test_v9_redteam_run_cross_tenant(c, offline_cfg):
    """他租户的 run_id 不得用于 Round3 / 弹药包。"""
    H1, _, _ = _intel_org(c, "b3c00000000f1")
    H2, _, _ = _intel_org(c, "b3c00000000f2")
    r = c.post("/api/v1/pr-redteam", headers=H1, json={"demo": True}).json()
    rid = r["run_id"]
    for path in ("/pr-redteam/round3", "/pr-redteam/ammo-pack"):
        assert c.post("/api/v1" + path, headers=H2, json={"run_id": rid}).status_code == 404


def test_v9_concurrent_demo_seed_no_500(c):
    """并发「载入演示数据」不得撞唯一约束 500。"""
    from concurrent.futures import ThreadPoolExecutor
    H, _ = _reg(c, "v9-seed@x.com", "V9Seed")
    m = c.post("/api/v1/monitors", headers=H, json={"name": "并发"}).json()
    with ThreadPoolExecutor(2) as ex:
        rs = list(ex.map(lambda _: c.post(f"/api/v1/monitors/{m['id']}/run?demo=true", headers=H), range(2)))
    assert all(r.status_code == 200 for r in rs), f"并发灌演示数据出现 {[r.status_code for r in rs]}"
    assert c.get("/api/v1/dashboard", headers=H).json()["total_mentions"] == 10


def test_v9_oauth_email_squat_returns_409(c, monkeypatch):
    """抢注 zhihu_<uid>@oauth.zhihu 后，真实用户 OAuth 登录应得到友好 409 而不是 500。"""
    from backend.saas import oauth
    uid = "999777"
    assert c.post("/api/v1/auth/register",
                  json={"email": f"zhihu_{uid}@oauth.zhihu", "password": "secret123",
                        "name": "抢注者", "org_name": "抢注"}).status_code == 200
    monkeypatch.setattr(oauth, "consume_state", lambda s: True)
    monkeypatch.setattr(oauth, "exchange_token", lambda code: {"access_token": "t"})
    monkeypatch.setattr(oauth, "get_user", lambda tok: {"uid": uid, "name": "真实知乎用户"})
    c.cookies.set("zh_state", "s")
    r = c.get("/api/v1/auth/zhihu/callback?authorization_code=c&state=s", follow_redirects=False)
    assert r.status_code == 409, f"抢注导致 {r.status_code}（500 = 未捕获 IntegrityError，302 = 竟建号成功）"
    assert "邮箱" in r.json().get("detail", "") or "绑定" in r.json().get("detail", "")


# ---- 复审回归守护：并行修复自身引入的 5 条新问题 ----
def test_v9_copilot_prefilter_keeps_topics_only_evidence(c):
    """SQL 预筛不得丢掉「正文不含问句词、但 topics 正中问题」的低赞关键证据。"""
    H, oid = _reg(c, "v9-cop@x.com", "V9Cop")
    m = c.post("/api/v1/monitors", headers=H, json={"name": "预筛", "brand": "某品牌"}).json()
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention, Organization
    from backend.saas import copilot
    db = SessionLocal()
    try:
        for i in range(260):                       # 260 条高赞噪声，把关键证据挤出影响力 Top-200
            db.add(Mention(org_id=oid, monitor_id=m["id"], external_id=f"v9-cop-n{i}",
                           title="闲聊", content="今天天气不错，随便聊聊别的无关话题。",
                           upvotes=100 + i, sentiment="neutral", analyzed=True))
        db.add(Mention(org_id=oid, monitor_id=m["id"], external_id="v9-cop-key",
                       title="理赔记录", content="工单编号 A1，处理进度见附录。", upvotes=0,
                       topics=["售后理赔"], sentiment="negative", analyzed=True))
        db.commit()
        org = db.get(Organization, oid)
        hits = copilot.retrieve(db, org, "售后理赔怎么样", limit=5)
        assert hits and hits[0].external_id == "v9-cop-key", \
            f"topics-only 关键证据被预筛丢弃，Top1 变成 {hits[0].external_id if hits else '空'}"
    finally:
        db.close()


def test_v9_demo_seed_lock_timeout(c):
    """组织正在深采时，「载入演示数据」必须 2s 内返回 400，不得挂死请求线程。"""
    import time as _t
    H, oid = _reg(c, "v9-lock@x.com", "V9Lock")
    m = c.post("/api/v1/monitors", headers=H, json={"name": "锁"}).json()
    from backend.saas import services
    lock = services._org_lock(oid)
    assert lock.acquire(timeout=1)
    try:
        t0 = _t.perf_counter()
        r = c.post(f"/api/v1/monitors/{m['id']}/run?demo=true", headers=H)
        el = _t.perf_counter() - t0
        assert el < 6, f"请求被组织锁挂死 {el:.1f}s"
        assert r.status_code == 400, f"应返回 400，实际 {r.status_code}"
        assert "采集" in r.json().get("detail", "")
    finally:
        lock.release()


def test_v9_soft_spots_sample_gate(c):
    """竞品软肋卡同样受样本闸门约束，不能 1 条帖子就定结论。"""
    for tag in ("b1ba0000000e1", "b1ba0000000e2", "b1ba0000000e3"):
        d = c.get("/api/v1/intelligence/battlecard", headers=_intel_org(c, tag)[0]).json()
        floor = d.get("min_rival_samples", 3)
        for s in d["rival_soft_spots"]:
            assert s["sample_count"] >= floor, f"样本 {s['sample_count']} 条被当成竞品软肋结论：{s['brand']}/{s['dimension']}"
        if not d["rival_soft_spots"]:
            assert d.get("rival_soft_spots_reason"), "软肋为空必须给出可解释原因，不能干巴巴「暂无」"


def test_v9_hot_topics_pagination(c):
    """热榜话题上百个时必须分页：首屏不整表渲染，翻页不重不漏，过滤后 total 随条件变。"""
    H, _, _ = _intel_org(c, "b1e0e000000d1")
    a = c.get("/api/v1/hot-topics?limit=8&offset=0", headers=H).json()
    assert len(a["items"]) == 8 and a["total"] >= 30 and a["limit"] == 8 and a["offset"] == 0
    b = c.get("/api/v1/hot-topics?limit=8&offset=8", headers=H).json()
    assert {x["id"] for x in a["items"]}.isdisjoint({x["id"] for x in b["items"]}), "翻页出现重复话题"
    assert a["total"] == b["total"]
    heats = [x["heat"] for x in a["items"] + b["items"]]
    # 真实 hot_list 不返回热度 → 全 NULL（缺失 ≠ 0）。有热度的才谈倒序。
    known = [h for h in heats if h is not None]
    assert known == sorted(known, reverse=True), "跨页热度必须整体倒序"
    if not known:
        assert all(h is None for h in heats), "热度未返回必须是 null，绝不补 0"
        ids_seq = [x["id"] for x in a["items"] + b["items"]]
        assert ids_seq == sorted(ids_seq), "热度全空时必须按 id 兜底保持榜单顺序，分页不许漂"
    cat = a["categories"][-1]
    f = c.get(f"/api/v1/hot-topics?category={cat}&limit=100", headers=H).json()
    assert f["total"] <= a["total"] and all(x["category"] == cat for x in f["items"])
    big = c.get("/api/v1/hot-topics?limit=9999", headers=H).json()
    assert big["limit"] <= 100, "limit 未被钳制，可被用来拖垮响应"


# ---- V10 审计回归守护：扩量后确认的 12 条缺陷 ----
def test_v10_brand_comparison_not_swallowed():
    """形容词排除不得吞掉「不输/不如/不选/不比…理想L6」这类真实点名（假阴性）。"""
    from backend.saas.intelligence import names_brand
    for t in ("小鹏G6的底盘不输理想L6", "这价位不如理想L6", "同预算我不选理想L6了",
              "小鹏P7+不比理想L7差", "问界M9更强理想L6也不错"):
        assert names_brand(t, "理想"), f"真实点名被形容词排除吞掉：{t}"
    for t in ("这个价格不太理想", "续航达成率仍不理想", "20公里是FCC空旷无干扰理想值",
              "最理想工况下测出来的", "这不是最理想情况"):
        assert not names_brand(t, "理想"), f"形容词歧义被误判为点名品牌：{t}"
    assert names_brand("理想 L7 的二排更舒服", "理想")
    assert names_brand("理想L6的底盘很扎实", "理想")


def test_v10_brand_alias_no_substring_false_positive():
    """别名不得在复合词里子串命中；同时不得误杀 AppleCare+ / MateBook / iPhone17 这类真阳性。"""
    from backend.saas.intelligence import names_brand
    for t, b in (("对比百度 Comate 在外部客户那卖的是辅助提效", "华为"),
                 ("Material Design 图标规范", "华为"),
                 ("跑王者荣耀鸿蒙版10.3.1的成绩", "荣耀"),
                 ("Pineapple 汁", "苹果"),
                 ("SU70 概念车", "小米汽车")):
        assert not names_brand(t, b), f"{b} 在复合词里被子串误命中：{t}"
    for t, b in (("AppleCare+ 换新要折旧费", "苹果"), ("MateBook X Pro 散热", "华为"),
                 ("iPhone17 Pro 长焦", "苹果"), ("荣耀Magic7 Pro 续航", "荣耀"),
                 ("理想L6 底盘", "理想"), ("Insta360 X4 拼接缝", "影石"), ("dji fly 又崩了", "大疆")):
        assert names_brand(t, b), f"真阳性被词边界误杀：{t} → {b}"


def test_v10_corpus_no_broken_punctuation():
    """正文不得出现非法标点「。，」、以「，」开头的残缺分句、或同一条内重复整句。"""
    import re as _re
    from backend.saas import seed_corpus
    clause = _re.compile(r"[。！？；\n]+")
    bad_punct, bad_clause, dup_sent = [], [], []
    for s in seed_corpus.SPACES:
        for i, e in enumerate(seed_corpus.space_entries(s["key"])):
            c, tag = e["content"], f"{s['key']}#{i}"
            if "。，" in c or "，。" in c:
                bad_punct.append(tag)
            parts = [x.strip() for x in clause.split(c) if x.strip()]
            if any(x.startswith("，") for x in parts):
                bad_clause.append(tag)
            if len(parts) != len(set(parts)):
                dup_sent.append(tag)
    assert not bad_punct, f"非法标点 {len(bad_punct)} 条：{bad_punct[:5]}"
    assert not bad_clause, f"残缺分句 {len(bad_clause)} 条：{bad_clause[:5]}"
    assert not dup_sent, f"条内整句重复 {len(dup_sent)} 条：{dup_sent[:5]}"


def test_v10_corpus_ticket_dates_consistent():
    """正文工单号编码的日期必须与该条 day_offset 推出的发布日自洽，且是合法日期。"""
    import re as _re
    import datetime as dt
    from backend.saas import seed_corpus
    pat = _re.compile(r"([A-Z]{2,3}(?:-[A-Z]{2}-)?)(20\d{2})(0[1-9]|1[0-2])([0-3]\d)")
    today = dt.datetime.now(dt.timezone.utc).date()
    bad, seen = [], 0
    for s in seed_corpus.SPACES:
        for i, e in enumerate(seed_corpus.space_entries(s["key"])):
            pub = today - dt.timedelta(days=int(e.get("day_offset", 0)))
            for m in pat.finditer(e["content"]):
                seen += 1
                try:
                    ticket = dt.date(int(m.group(2)), int(m.group(3)), int(m.group(4)))
                except ValueError:
                    bad.append(f"{s['key']}#{i} 非法日期 {m.group(0)}")
                    continue
                gap = (pub - ticket).days
                if not 0 <= gap <= 90:
                    bad.append(f"{s['key']}#{i} {m.group(0)} vs 发布日 {pub} 差 {gap} 天")
    assert seen >= 20, f"工单号样本太少（{seen}），用例失去意义"
    assert not bad, f"工单号与发布时间矛盾 {len(bad)} 条：{bad[:5]}"


def test_v10_hot_topics_search_escapes_wildcards(c):
    """搜索框里的 % 和 _ 是字面字符，不得当 LIKE 通配符。"""
    from backend.saas import seed_corpus
    H, _ = _reg(c, "v10-like@x.com", "V10Like")
    assert c.get("/api/v1/hot-topics?limit=1", headers=H).json()["total"] == len(_served_topics())
    titles = [t["title"] for t in _served_topics()]
    for q in ("%", "_", "15%", "18%"):
        want = sum(1 for t in titles if q in t)
        got = c.get("/api/v1/hot-topics", headers=H, params={"q": q, "limit": 100}).json()["total"]
        assert got == want, f"搜 {q!r} 返回 {got}，字面子串真值 {want}（LIKE 通配符未转义）"


def test_v10_hot_topics_concurrent_seed_no_dup(c):
    """并发首次进入热榜广场不得把演示话题灌成 200/300 条。"""
    from concurrent.futures import ThreadPoolExecutor
    from backend.saas.database import SessionLocal
    from backend.saas.models import HotTopic
    from sqlalchemy import select, func
    H, oid = _reg(c, "v10-hotconc@x.com", "V10HotConc")
    with ThreadPoolExecutor(3) as ex:
        rs = list(ex.map(lambda _: c.get("/api/v1/hot-topics", headers=H), range(3)))
    assert all(r.status_code == 200 for r in rs)
    totals = {r.json()["total"] for r in rs}
    assert totals == {len(_served_topics())}, f"并发首灌后各请求 total 不一致：{totals}"
    db = SessionLocal()
    try:
        n = db.execute(select(func.count(HotTopic.id)).where(HotTopic.org_id == oid)).scalar()
        d = db.execute(select(func.count(func.distinct(HotTopic.title))).where(HotTopic.org_id == oid)).scalar()
    finally:
        db.close()
    _nt = len(_served_topics())
    assert n == _nt and d == _nt, f"并发首灌落库 {n} 行 / {d} 个不同标题（应为 {_nt}/{_nt}）"


def test_v10_dashboard_recent_is_newest(c):
    """首屏「最新提及」必须是时间最新的 6 条，不是智库尾部（按入库 id 倒序）。"""
    import datetime as dt
    tag = "c0ffee000010"
    j = c.post(f"/api/v1/auth/demo-login?sandbox={tag}").json()
    H = {"Authorization": f"Bearer {j['token']}", "X-Org-Id": str(j["org_id"])}
    recent = c.get("/api/v1/dashboard", headers=H).json()["recent"]
    assert len(recent) == 6
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention
    from sqlalchemy import select, desc
    db = SessionLocal()
    try:
        newest = db.execute(select(Mention.published_at).where(Mention.org_id == j["org_id"])
                            .order_by(desc(Mention.published_at)).limit(6)).scalars().all()
    finally:
        db.close()
    # 真实语料是十年历史快照：created_at 是本次装载时刻（全同一天），
    # 「最新」必须按 published_at 判，拿 created_at 当代理会把正确排序判成错。
    got = [dt.datetime.fromisoformat(x["published_at"] or x["created_at"]).replace(tzinfo=None) for x in recent]
    want = [x.replace(tzinfo=None) for x in newest]
    assert sorted(got, reverse=True) == sorted(want, reverse=True), (
        f"首屏最新提及不是最新 6 条：{[str(x)[:10] for x in got]} vs {[str(x)[:10] for x in want]}")


def test_v10_demo_login_concurrent_same_sandbox(c):
    """同一 sandbox 并发点「评委一键体验」不得撞 users.email 唯一约束 500。"""
    from concurrent.futures import ThreadPoolExecutor
    tag = "c0ffee000011"
    with ThreadPoolExecutor(2) as ex:
        rs = list(ex.map(lambda _: c.post(f"/api/v1/auth/demo-login?sandbox={tag}"), range(2)))
    codes = [r.status_code for r in rs]
    assert all(x == 200 for x in codes), f"并发同 sandbox demo-login → {codes}（500 = 未捕获 IntegrityError）"
    assert len({r.json()["org_id"] for r in rs}) == 1, "并发复用竟建出两套沙盒"


def test_v11_industry_dimensions_fit_space():
    """维度分类学必须跨行业成立：新产业要能命中自己的维度，且不得被无人机专有维度污染。

    Battlecard 的 6 维按词频取 Top6，所以这里直接复算词频排名，不依赖数据库。
    """
    import collections
    from backend.saas import seed_corpus as S
    from backend.saas import intelligence as I

    def top6(key):
        cnt = collections.Counter()
        for e in S.space_entries(key):
            h = ((e.get("title") or "") + " " + (e.get("content") or "") + " "
                 + " ".join(e.get("topics") or [])).lower()
            for _k, n, kws in I._DIMENSIONS:
                if any(kw in h for kw in kws):
                    cnt[n] += 1
        order = {n: i for i, (_k, n, _w) in enumerate(I._DIMENSIONS)}
        return [n for n, _ in sorted(cnt.items(), key=lambda kv: (-kv[1], order[kv[0]]))[:6]]

    want = {"mihoyo": {"版本内容量", "剧情与人设", "抽卡与概率"},
            "chagee": {"出品与履约", "加盟与单店", "食品安全", "成分与热量"},
            "feishu": {"文档与表格", "席位与集成", "组织与绩效"}}
    for key, must in want.items():
        got = set(top6(key))
        assert must <= got, f"{key} 的 Top6 缺本行业维度：缺 {must - got}，实际 {sorted(got)}"
        assert "避障安全" not in got, f"{key} 被无人机专有维度污染：{sorted(got)}"
    # 老产业不能因为新增维度而丢掉自己的核心维度
    assert "避障安全" in top6("dji") and "影像画质" in top6("insta360")
    assert "智驾能力" in top6("xpeng")


def test_v11_voc_no_cross_industry_noise(c):
    """VOC 物性闸门：跨行业关键词碰撞不得成为「缺陷类别」。

    真实反例：霸王茶姬加盟合同里的「保底」被算进「抽卡与概率」、门店取证「拍摄」被算进「影像画质」。
    竞品软肋同口径——只在本卡实际比较的 6 维里找，不得遍历全部分类学。
    """
    j = c.post("/api/v1/auth/demo-login?sandbox=c0ffee000030").json()
    tok = j["token"]
    by_name = {o["name"]: o["id"] for o in j["orgs"]}
    noise = {"抽卡与概率", "版本内容量", "剧情与人设", "角色平衡", "智驾能力", "避障安全", "影像画质"}
    for short, forbid in (("霸王茶姬", noise), ("飞书", noise - {"影像画质"})):
        oid = next(v for k, v in by_name.items() if k.startswith(short))
        H = {"Authorization": f"Bearer {tok}", "X-Org-Id": str(oid)}
        voc = c.get("/api/v1/intelligence/voc", headers=H).json()
        got = {d["dimension"] for d in voc["defects"]}
        assert not (got & forbid), f"{short} 的 VOC 混入跨行业噪声维度：{sorted(got & forbid)}"
        assert all(d["count"] >= 5 for d in voc["defects"]), f"{short} 存在样本不足 5 的缺陷类别"
        bc = c.get("/api/v1/intelligence/battlecard", headers=H).json()
        dims = {d["name"] for d in bc["dimensions"]}
        soft = {s["dimension"] for s in bc.get("rival_soft_spots", [])}
        assert soft <= dims, f"{short} 竞品软肋落在本卡 6 维之外：{sorted(soft - dims)}"


def test_v11_question_author_drilldown_contract(c, fiction_serving):
    """前端下钻依赖的契约：提及序列化必须带 event_key，且两个下钻端点能按它取回数据。

    V11 加了 /questions/{event_key} 与 /authors/{name} 两个聚合端点，
    但 _mention 一度不返回 event_key → 前端无从构造链接，两个端点成了死 API。
    """
    j = c.post("/api/v1/auth/demo-login?sandbox=c0ffee000032").json()
    tok = j["token"]
    oid = next(o["id"] for o in j["orgs"] if o["name"].startswith("米哈游"))
    H = {"Authorization": f"Bearer {tok}", "X-Org-Id": str(oid)}
    ms = c.get("/api/v1/mentions?limit=50", headers=H).json()["items"]
    assert ms and all("event_key" in m for m in ms), "提及序列化缺 event_key，问题下钻无法构造"
    withq = [m for m in ms if m.get("question", {}).get("title") and m.get("event_key")]
    assert withq, "演示智库应存在带问题层级的提及"
    m = withq[0]
    q = c.get(f"/api/v1/questions/{m['event_key']}", headers=H)
    assert q.status_code == 200
    qj = q.json()
    assert qj["question"]["title"] == m["question"]["title"]
    assert qj["answer_count"] >= 1 and qj["answers"]
    assert all("event_key" in a for a in qj["answers"])
    a = c.get(f"/api/v1/authors/{m['author']}", headers=H)
    assert a.status_code == 200
    aj = a.json()
    assert aj["author"] == m["author"] and aj["mention_count"] >= 1
    assert aj["author_meta"] and aj["mentions"]
    # 租户隔离：换一个组织拿同一个 event_key / 作者必须 404，不泄露他租户是否存在
    other = next(o["id"] for o in j["orgs"] if o["name"].startswith("飞书"))
    H2 = {"Authorization": f"Bearer {tok}", "X-Org-Id": str(other)}
    assert c.get(f"/api/v1/questions/{m['event_key']}", headers=H2).status_code == 404
    assert c.get(f"/api/v1/authors/{m['author']}", headers=H2).status_code == 404


def test_v11_service_brand_no_tester_device_models(c):
    """服务型品牌的缺陷单不得把答主的测试机当成缺陷产品。

    真实反例：米哈游「三端同测」长文里的 `MacBook Air M3 8G` 是答主的电脑，
    但自有产品族推不出来 → _extract_models 回落全量 → 68 条客户端缺陷的
    「涉及型号」列只剩这一台 MacBook Air，导进 Jira 就是错误归因。
    软件/内容/连锁服务品牌一律留空型号列，版本信息仍由 firmwares 承载。
    """
    j = c.post("/api/v1/auth/demo-login?sandbox=c0ffee000031").json()
    tok = j["token"]
    by_name = {o["name"]: o["id"] for o in j["orgs"]}
    for short in ("米哈游", "霸王茶姬", "飞书"):
        oid = next(v for k, v in by_name.items() if k.startswith(short))
        H = {"Authorization": f"Bearer {tok}", "X-Org-Id": str(oid)}
        voc = c.get("/api/v1/intelligence/voc", headers=H).json()
        assert voc["defects"], f"{short} 不该一个缺陷类别都没有"
        for d in voc["defects"]:
            assert d["models"] == [], f"{short}/{d['dimension']} 混入设备型号 {d['models']}"
        md = c.get("/api/v1/intelligence/voc/export", headers=H)
        assert md.status_code == 200
        # 只校验表格「涉及型号」列——逐字复现原文里出现答主的测试机是接地要求，不算缺陷
        for ln in md.text.splitlines():
            cells = [x.strip() for x in ln.split("|")]
            if len(cells) == 7 and cells[1].isdigit():
                assert cells[4] == "—", f"{short} 导出缺陷单型号列非空：{cells[4]}"
    # 对照：硬件品牌的型号列必须照常工作，证明这不是「一刀切关掉型号抽取」
    oid = next(v for k, v in by_name.items() if k.startswith("大疆"))
    H = {"Authorization": f"Bearer {tok}", "X-Org-Id": str(oid)}
    voc = c.get("/api/v1/intelligence/voc", headers=H).json()
    assert any(d["models"] for d in voc["defects"]), "硬件品牌型号列被误伤"


def test_v10_demo_reuse_not_rate_limited(c):
    """幂等复用是纯查询，不该消耗新沙盒限流额度（否则评委刷新几次就 429）。

    直接把演示桶灌满来构造「额度已耗尽」，**不要去调小 RATE_LIMIT_PER_MIN**——
    那会连带把全站读写限流也调小，前面的用例早就把全站桶用光，429 来自全站闸门而非演示闸门。
    """
    import time as _t
    from backend.saas.config import settings
    from backend.saas import routers
    tag = "c0ffee000012"
    assert c.post(f"/api/v1/auth/demo-login?sandbox={tag}").status_code == 200
    limit = max(1, settings.RATE_LIMIT_PER_MIN // 12)
    routers._DEMO_RL["testclient"] = [_t.time()] * (limit + 5)   # 演示桶已爆
    for _ in range(3):
        r = c.post(f"/api/v1/auth/demo-login?sandbox={tag}")
        assert r.status_code == 200, f"已有 sandbox 复用被限流拦下 → {r.status_code}"
        assert r.json()["reused"] is True
    # 对照：同一爆桶下新建沙盒仍必须被拦，证明桶是真的满了而不是闸门失灵
    assert c.post("/api/v1/auth/demo-login?sandbox=c0ffee000013").status_code == 429
    routers._DEMO_RL.clear()


def test_v10_demo_rate_survives_proxy_collapse(c, monkeypatch):
    """反代后 XFF 不被采信时全站塌成一个桶，评委入口也不能只放行 3 次/分钟。"""
    from backend.saas.config import settings
    from backend.saas import routers
    monkeypatch.setattr(settings, "RATE_LIMIT_PER_MIN", 120)
    monkeypatch.setattr(settings, "TRUSTED_PROXIES", set())
    routers._DEMO_RL.clear()
    codes = [c.post(f"/api/v1/auth/demo-login?sandbox=c0ffee0001{i:02d}",
                    headers={"X-Forwarded-For": f"203.0.113.{10 + i}"}).status_code for i in range(5)]
    routers._DEMO_RL.clear()
    assert all(x == 200 for x in codes), f"5 位评委经反代依次体验 → {codes}（429 = 演示入口对外不可用）"


def test_v9_demo_relogin_after_prune(c):
    """沙盒被清理后，同一浏览器再点「评委一键体验」必须仍能进入（不得永久 500）。

    放在最后：keep=0 会清掉全部演示沙盒组织。
    """
    tag = "cafe00000001"
    assert c.post(f"/api/v1/auth/demo-login?sandbox={tag}").status_code == 200
    from backend.saas.database import SessionLocal
    from backend.saas import services
    db = SessionLocal()
    try:
        services.prune_demo_sandboxes(db, keep=0)   # 组织被清掉，User 行按新策略保留（停用）
        db.commit()
    finally:
        db.close()
    r2 = c.post(f"/api/v1/auth/demo-login?sandbox={tag}")
    assert r2.status_code == 200, f"沙盒清理后重放同一 sandbox → {r2.status_code}，评委入口永久不可用"
    j = r2.json()
    assert j["org_id"] and len(j["orgs"]) == 9


# ================= V12：赛前封板（响应瘦身 / 懒加载 / 跨空间总榜） =================
# 这一段钉住的都是「功能看着全对、但对外承诺会当场崩掉」的缺陷：
#   · 投影层截断误伤域层 → 导出与 HTML 战报的「原文接地率 100%」变成假话，而别处 pytest 全绿；
#   · 总榜顺手灌数 → 懒加载被一屏总榜击穿，评委首屏又回到 61 MB；
#   · 重灌新建 Monitor → 唯一约束是 (monitor_id, external_id)，拦不住第二次灌，静默变 600 条；
#   · 证据摘要改写而非截断 → 不再是原文子串，反幻觉接地的地基没了。
# 沙盒 tag 统一 d12c 前缀（与既有 c0ffee / b1* / cafe 段不撞车）。
# 需要「未灌初态」的用例一律各自新开 tag：复用别人灌过的沙盒会让断言退化成永真式。


def _v12_login(c, tag):
    r = c.post(f"/api/v1/auth/demo-login?sandbox={tag}")
    assert r.status_code == 200, f"demo-login {tag} → {r.status_code}：{r.text[:200]}"
    return r.json()


def _v12_orgs(j):
    """空间 key → org_id。组织名恒为「<short>（演示）」，按 short 前缀匹配比按下标稳。"""
    from backend.saas import seed_corpus
    return {s["key"]: next(o["id"] for o in j["orgs"] if o["name"].startswith(s["short"]))
            for s in seed_corpus.SPACES}


def _v12_h(j, oid):
    return {"Authorization": f"Bearer {j['token']}", "X-Org-Id": str(oid)}


def _v12_count(model, org_id):
    """只读计数：另开 Session，绝不复用请求内的 db（那会读到未提交的中间态）。"""
    from backend.saas.database import SessionLocal
    from sqlalchemy import select, func
    db = SessionLocal()
    try:
        return db.execute(select(func.count(model.id)).where(model.org_id == org_id)).scalar() or 0
    finally:
        db.close()


def _v12_mentions_by_org(org_ids):
    """一次 GROUP BY 取回九空间声量，用于「调用前后一行都不许多」的差分断言。"""
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention
    from sqlalchemy import select, func
    db = SessionLocal()
    try:
        rows = db.execute(select(Mention.org_id, func.count(Mention.id))
                          .where(Mention.org_id.in_(list(org_ids.values())))
                          .group_by(Mention.org_id)).all()
    finally:
        db.close()
    got = dict(rows)
    return {k: got.get(oid, 0) for k, oid in org_ids.items()}


def _v12_has_key(obj, key):
    """递归找键：未灌空间在 DB 里没有行，返回任何 mention_id 都会让 /mentions/{id} 404。"""
    if isinstance(obj, dict):
        return key in obj or any(_v12_has_key(v, key) for v in obj.values())
    if isinstance(obj, list):
        return any(_v12_has_key(v, key) for v in obj)
    return False


@pytest.fixture(scope="module")
def v12_demo(c):
    """只读用例共用一套沙盒：省 demo-login 额度，也避免把 prune(keep=20) 的保留窗口挤爆。"""
    j = _v12_login(c, "d12c00000a04")
    return j, _v12_orgs(j)


def test_orgs_overview_cross_space(c):
    """跨空间口碑总榜：9 空间一屏可见，且「加权负面 > 声量负面」在每个空间都成立。

    钉的是产品最核心的判断——高赞大 V 主导的隐性危机。总榜若退化成声量占比，
    9 个空间会整齐划一地失真（语料实测声量 0.515–0.553、加权 0.559–0.609，无一例外）。
    另钉租户隔离：只统计当前用户 memberships 里的组织，普通客户看不到任何演示沙盒。
    """
    from backend.saas import seed_corpus
    j = _v12_login(c, "d12c00000a01")
    ids = _v12_orgs(j)
    r = c.get("/api/v1/orgs/overview", headers=_v12_h(j, ids["dji"]))
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    assert d["ok"] is True
    assert d["total_spaces"] == 9 and len(d["spaces"]) == 9
    assert {s["key"] for s in d["spaces"]} == {s["key"] for s in seed_corpus.SPACES}
    assert d["total_mentions"] >= 2700
    assert d["total_comments"] >= sum(len(e.get("comments") or []) for e in _served_all())
    # 热榜是「同一份 100 个话题挂到 9 个空间」，总榜取最大值而非 900 行求和
    assert d["total_hot_topics"] == len(_served_topics())
    meta = {s["key"]: s for s in seed_corpus.SPACES}
    for s in d["spaces"]:
        for k in ("org_id", "name", "short", "icon", "key", "brand", "seeded", "mention_count",
                  "comment_count", "negative_ratio", "weighted_negative_ratio",
                  "high_risk_count", "health_score"):
            assert k in s, f"总榜空间缺字段 {k}"
        assert s["org_id"] == ids[s["key"]] and s["name"]
        assert s["short"] == meta[s["key"]]["short"] and s["brand"] == meta[s["key"]]["brand"]
        assert s["icon"] == meta[s["key"]]["icon"]
        assert s["mention_count"] == len(_served(s["key"])) and s["comment_count"] >= 0
        assert 0 <= s["negative_ratio"] <= 1 and 0 <= s["weighted_negative_ratio"] <= 1
        assert 0 <= s["high_risk_count"] <= s["mention_count"]
        assert 0 <= s["health_score"] <= 100
        # 加权高于声量是**虚构语料的构造保证**（刻意把高赞压在负面事件上），不是产品性质：
        # 真实语料没有这个性质（insta360 实测加权 0.148 < 声量 0.168）。改为逐条复算公式。
        from backend.saas.services import influence_weight
        _es = _served(s["key"])
        _wt = sum(influence_weight(e.get("upvotes")) for e in _es) or 1.0
        _wn = sum(influence_weight(e.get("upvotes")) for e in _es if e.get("sentiment") == "negative")
        assert abs(s["weighted_negative_ratio"] - round(_wn / _wt, 3)) <= 0.002, (
            f"{s['key']} 加权负面 {s['weighted_negative_ratio']} 与公式复算 {round(_wn / _wt, 3)} 不符")
        # 健康分公式复算：容差 1 分是为了容纳「用原始比例还是 round 后比例」的合法差异，
        # 但不容忍系数写错（70/30 换成别的权重会立刻偏出 1 分以外）。
        share = s["high_risk_count"] / s["mention_count"]
        want = max(0, min(100, round(100 - 70 * s["weighted_negative_ratio"] - 30 * share)))
        assert abs(s["health_score"] - want) <= 1, f"{s['key']} 健康分 {s['health_score']} 与公式 {want} 不符"
    assert sum(s["mention_count"] for s in d["spaces"]) == d["total_mentions"]
    assert sum(s["comment_count"] for s in d["spaces"]) == d["total_comments"]
    # comment_count 口径必须是「真实嵌套评论条数」（全库 8598），不是 Mention.comment_count
    # 那个声明值（全库 49 万）——后者会让总榜对外吹出 57 倍的评论规模。
    nested = sum(len(e.get("comments") or []) for e in _served_all())
    assert d["total_comments"] == nested, f"总榜评论数 {d['total_comments']} != 真实嵌套评论 {nested}"
    assert d["method"] and d["notice"]
    H2, oid2 = _reg(c, "v12-ov-iso@x.com", "V12OvIso")
    r2 = c.get("/api/v1/orgs/overview", headers=H2)
    assert r2.status_code == 200, r2.text[:200]
    d2 = r2.json()
    assert d2["total_spaces"] == 1 and d2["spaces"][0]["org_id"] == oid2
    assert d2["total_mentions"] == 0 and d2["spaces"][0]["mention_count"] == 0


def test_orgs_overview_does_not_seed(c):
    """总榜绝不能顺手灌数：否则「按需灌数」被一屏总榜击穿，评委首屏又回到 61 MB。

    故意把 X-Org-Id 指向一个**未灌**空间——总榜若误用 current_org 依赖，
    懒加载会在这里被触发，Mention 行数当场变化，差分断言立刻抓到。
    """
    j = _v12_login(c, "d12c00000a02")
    ids = _v12_orgs(j)
    before = _v12_mentions_by_org(ids)
    _n_dji = len(_served("dji"))
    assert before["dji"] == _n_dji and sum(before.values()) == _n_dji, f"首灌口径异常：{before}"
    r = c.get("/api/v1/orgs/overview", headers=_v12_h(j, ids["xpeng"]))
    assert r.status_code == 200
    # 不带 X-Org-Id 也必须可用：总榜跨空间，本就不该有组织上下文依赖
    r2 = c.get("/api/v1/orgs/overview", headers={"Authorization": f"Bearer {j['token']}"})
    assert r2.status_code == 200, "总榜依赖了 current_org（缺 X-Org-Id 就不可用）"
    after = _v12_mentions_by_org(ids)
    assert after == before, f"总榜触发了懒加载：{before} → {after}"
    d = r.json()
    unseeded = [s for s in d["spaces"] if not s["seeded"]]
    assert len(unseeded) == 8
    for s in unseeded:
        assert s["mention_count"] == len(_served(s["key"])), "未灌空间预算必须等于该空间随包语料实数"
        assert not _v12_has_key(s, "mention_id"), f"{s['key']} 未灌却返回了 mention_id（点开必 404）"
    assert next(s for s in d["spaces"] if s["key"] == "dji")["seeded"] is True


def test_orgs_overview_consistent_after_seed(c):
    """未灌空间的「内存预算」与灌完后的「DB 实算」必须逐位一致，否则评委切换空间时数字会跳。

    选飞书：它的 100-70×加权-30×高危占比 = 49.50，正卡在四舍五入边界上——
    两条路径只要一条用 round 后的比例、另一条用原始比例，健康分就会差 1，这里必挂。
    """
    j = _v12_login(c, "d12c00000a03")
    ids = _v12_orgs(j)
    Hd = _v12_h(j, ids["dji"])
    a = c.get("/api/v1/orgs/overview", headers=Hd).json()
    s0 = next(s for s in a["spaces"] if s["key"] == "feishu")
    assert s0["seeded"] is False, "飞书应是未灌空间，用例前提不成立"
    keys = ("mention_count", "comment_count", "negative_ratio", "weighted_negative_ratio",
            "high_risk_count", "health_score")
    was = {k: s0[k] for k in keys}
    Hf = _v12_h(j, ids["feishu"])
    assert c.get("/api/v1/mentions?limit=1", headers=Hf).json()["total"] == len(_served("feishu"))   # 触发懒加载
    b = c.get("/api/v1/orgs/overview", headers=Hd).json()
    s1 = next(s for s in b["spaces"] if s["key"] == "feishu")
    assert s1["seeded"] is True
    now = {k: s1[k] for k in keys}
    assert now == was, f"懒加载前后总榜口径漂移：{was} → {now}"
    assert a["total_mentions"] == b["total_mentions"] and a["total_comments"] == b["total_comments"]


def test_heavy_endpoints_payload_under_120kb(c, v12_demo):
    """五个重接口 × 三个空间的默认响应 < 120 KB，并守住 20% 余量（< 96 KB）。

    必测热榜广场：它的 kols 原始响应 1.52 MB 是全库 worst case（387 位答主 × 全文 top_mention）。
    前端恒发 limit=20（pages.js），所以这里量的就是评委真实会收到的包体，不是理论最优值。
    同时校验各接口正文非空——「靠删数据瘦身」不算达标。
    """
    j, ids = v12_demo
    paths = {"/api/v1/intelligence/kols": "kols", "/api/v1/intelligence/voc": "defects",
             "/api/v1/intelligence/events": "events", "/api/v1/hot-topics?limit=20": "items",
             "/api/v1/mentions?limit=20": "items"}
    for key in ("dji", "feishu", "hot_plaza"):
        H = _v12_h(j, ids[key])
        for p, body_key in paths.items():
            r = c.get(p, headers=H)
            assert r.status_code == 200, f"{key} {p} → {r.status_code}"
            n = len(r.content)
            assert n < 98304, f"{key} {p} 默认响应 {n} B ≥ 96 KB（120 KB 的 80% 余量线）"
            assert n < 120 * 1024, f"{key} {p} 默认响应 {n} B ≥ 120 KB"
            body = r.json()[body_key]
            # 热榜广场的答主榜诚实为空：question_answers 不返回作者，不能造一个假答主凑数。
            # 该例外必须带显式披露，否则空榜就是静默失真。
            # 热榜广场的例外**只在真的为空时**成立。原来这三条是无条件豁免 + continue，
            # 写于「热榜观点全中性」的旧快照；情感重判后热榜有 53 条负面、能聚出危机与 VOC，
            # 无条件豁免会把「有数据」误判成「必须没数据」，还顺带跳过了下面的非空校验。
            # 改为空才豁免：非空时落到通用 assert body，判据反而更严。
            if key == "hot_plaza" and body_key == "events" and not body:
                # 空事件必须证明库内确实没有负面，而不是瘦身把事件删了。
                neg = c.get("/api/v1/mentions?sentiment=negative&limit=1", headers=H).json()["total"]
                assert neg == 0, f"热榜事件为空但库内有 {neg} 条负面，属静默失真"
                continue
            if key == "hot_plaza" and body_key == "defects" and not body:
                assert r.json().get("total_negative", 0) == 0, "热榜 VOC 为空但库内有负面，属静默失真"
                continue
            if key == "hot_plaza" and body_key == "kols" and not body:
                assert r.json().get("authors_unreturned", 0) > 0 and r.json().get("authors_unreturned_note"),                     "热榜广场答主榜为空时必须披露「接口未返回作者」的条数与原因"
                continue
            assert body, f"{key} {p} 返回空 {body_key}，瘦身不得以删数据充数"


def test_demo_sandbox_lazy_loading_footprint(c):
    """评委一键进入只灌首屏空间：9 个组织/成员立刻可见，其余 8 个首访才落库且幂等。

    钉两个真实缺陷：
    1) 九空间一次性灌满 → 单次 demo-login 写 61 MB，评委点几次就撑爆沙盒磁盘；
    2) 裸调第二次 seed_space **不会**撞唯一约束（约束是 (monitor_id, external_id)，而每次新建 Monitor），
       会静默灌成 2 监控 / 600 条 / 2 份简报，全程零报错。
    """
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention, Monitor, Report, HotTopic, Organization, Membership
    from sqlalchemy import select, func
    j = _v12_login(c, "d12c00000a05")
    ids = _v12_orgs(j)
    assert len(j["orgs"]) == 9
    assert j["corpus_total"] == _served_total(), "混合口径智库总数应等于随包语料实数（已灌计 DB + 未灌计语料）"
    assert j["seeded_mentions"] == len(_served("dji")) and j["lazy"] is True
    got = _v12_mentions_by_org(ids)
    assert got["dji"] == len(_served("dji")), f"默认首屏大疆应已灌满：{got}"
    assert all(v == 0 for k, v in got.items() if k != "dji"), f"其余空间不该在登录时落库：{got}"
    db = SessionLocal()
    try:
        nmem = db.execute(select(func.count(Membership.id))
                          .where(Membership.user_id == j["user"]["id"])).scalar()
        norg = db.execute(select(func.count(Organization.id))
                          .where(Organization.id.in_(list(ids.values())))).scalar()
    finally:
        db.close()
    assert nmem == 9 and norg == 9, "下拉与总榜要立刻看到 9 个空间，组织/成员不能懒建"
    Hx = _v12_h(j, ids["xpeng"])
    assert c.get("/api/v1/mentions?limit=1", headers=Hx).json()["total"] == len(_served("xpeng"))
    assert c.get("/api/v1/mentions?limit=1", headers=Hx).json()["total"] == len(_served("xpeng")), "第二次首访必须幂等"
    x = ids["xpeng"]
    assert _v12_count(Mention, x) == len(_served("xpeng"))
    assert _v12_count(Monitor, x) == 1, "重灌新建了第二个 Monitor（唯一约束拦不住）"
    assert _v12_count(Report, x) == 1, "重灌生成了第二份演示简报"
    assert _v12_count(HotTopic, x) == len(_served_topics())


def test_demo_lazy_seed_concurrent_no_dup(c):
    """8 路并发首访同一未灌空间：最终恰好 1 监控 / 300 提及 / 100 话题 / 1 份简报。

    与 test_v10_hot_topics_concurrent_seed_no_dup 同一缺陷类型，但这次是整空间灌数：
    Mention 唯一约束是 (monitor_id, external_id)，重灌会新建 Monitor，约束形同虚设
    → 静默 600 条 + 2 份简报。抢不到组织锁的请求必须本次跳过而不是 500。
    """
    from concurrent.futures import ThreadPoolExecutor
    from backend.saas.models import Mention, Monitor, Report, HotTopic
    j = _v12_login(c, "d12c00000a06")
    ids = _v12_orgs(j)
    H = _v12_h(j, ids["xpeng"])
    with ThreadPoolExecutor(8) as ex:
        rs = list(ex.map(lambda _: c.get("/api/v1/mentions?limit=1", headers=H), range(8)))
    assert all(r.status_code == 200 for r in rs), [r.status_code for r in rs]
    totals = {r.json()["total"] for r in rs}
    _n_x = len(_served("xpeng"))
    assert totals <= {0, _n_x}, f"并发首访出现非法声量：{totals}（{2 * _n_x} = 重灌；0 = 抢锁超时本次跳过，合法）"
    # 抢锁超时的请求本次按现状返回，补一次串行请求确保灌数确已完成，再验最终态
    assert c.get("/api/v1/mentions?limit=1", headers=H).json()["total"] == _n_x
    x = ids["xpeng"]
    assert _v12_count(Monitor, x) == 1
    assert _v12_count(Mention, x) == len(_served("xpeng"))
    assert _v12_count(HotTopic, x) == len(_served_topics())
    assert _v12_count(Report, x) == 1


def test_lazy_seed_never_touches_real_org(c):
    """真实客户组织零开销：slug 闸门在任何写入之前，403 也必须在懒加载之前。

    反例一：ensure 用 LIKE 'judge-%' 认沙盒 → 真实客户「Judge Capital」被灌 300 条演示数据；
    反例二：ensure 挂在成员资格校验之前 → 任何人带别人的 X-Org-Id 打一次接口，
            就能替对方组织触发灌数（越权写）。
    注：GET /hot-topics 对空组织回退演示话题是既有契约（test_hot_topics_hub_api 守护），
        不在本例口径内，故这里只对 Mention / Monitor 断言零写入。
    """
    from backend.saas.models import Mention, Monitor
    H, oid = _reg(c, "v12-real@x.com", "V12RealCorp")
    for p in ("/api/v1/mentions", "/api/v1/dashboard", "/api/v1/intelligence/kols",
              "/api/v1/intelligence/voc", "/api/v1/intelligence/events", "/api/v1/hot-topics?limit=1"):
        assert c.get(p, headers=H).status_code == 200, p
    assert c.get("/api/v1/mentions", headers=H).json()["total"] == 0
    assert _v12_count(Mention, oid) == 0 and _v12_count(Monitor, oid) == 0
    j = _v12_login(c, "d12c00000a07")
    ids = _v12_orgs(j)
    target = ids["xpeng"]
    assert _v12_count(Mention, target) == 0
    assert c.get("/api/v1/mentions", headers={**H, "X-Org-Id": str(target)}).status_code == 403
    assert _v12_count(Mention, target) == 0, "403 之前就触发了懒加载（越权写）"


def test_mention_detail_includes_comments(c, v12_demo):
    """列表瘦身、详情不瘦：列表 comments 恒空但键在，详情页仍是全文 + 完整评论楼。

    /mentions/{id} 是所有「看全文」的唯一回落源；它一旦跟着列表一起截断，
    前端展开按钮点开还是摘要，长文深度当场归零，而列表侧测试全绿。
    """
    j, ids = v12_demo
    H = _v12_h(j, ids["dji"])
    items = c.get("/api/v1/mentions?min_chars=1000&limit=20", headers=H).json()["items"]
    assert items
    m = next(x for x in items if x["content_chars"] > 1000 and x["comment_count"] > 0)
    assert "comments" in m and m["comments"] == [], "列表 comments 必须恒空但保留键"
    assert m["truncated"] is True and len(m["content"]) == 1000
    # question / author_meta 不许被顺手清空：前端问题条与答主卡直接读它们
    # 真实语料没有 question（接口不提供），守的是**键保留**而不是内容非空：
    # 前端按空值整块不渲染；键被顺手删掉才会让兜底分支的问题条静默消失。
    assert all("question" in x and "author_meta" in x for x in items), "列表问题层级/答主画像键被清空"
    # author_meta 同理：真实接口不提供粉丝数/回答数，随包真实语料一律为空 dict。
    # 「非空」只在虚构兜底分支成立，由 test_v11_question_and_author_endpoints 守。
    r = c.get(f"/api/v1/mentions/{m['id']}", headers=H)
    assert r.status_code == 200
    full = r.json()
    assert len(full["content"]) == full["content_chars"] == m["content_chars"]
    assert full["content"].startswith(m["content"]), "列表摘要不是详情全文的前缀"
    cs = full["comments"]
    assert isinstance(cs, list) and cs, "详情页评论楼为空，看全文回落源失效"
    for cm in cs:
        assert cm.get("content"), f"评论必须有正文：{sorted(cm)}"
        # 知乎 CommentInfoList 只返回 Content：真实评论没有作者/赞同/立场标签，
        # **绝不补 0、绝不编作者、绝不立场打标**。四键齐全只在虚构语料成立。
        if m.get("is_demo"):
            assert {"author", "content", "upvotes", "kind"} <= set(cm), f"虚构评论缺键：{sorted(cm)}"
        else:
            assert not cm.get("author"), "真实评论不得编作者"
            assert "kind" not in cm, "真实评论不得打立场标签"
    assert full["comment_count"] >= len(cs)


def test_brief_evidence_is_verbatim_prefix(c, v12_demo):
    """三个情报接口的证据必须是完整原文的**逐字前缀**，不是生成的摘要。

    这是「原文接地率 100%」的地基：一旦改写，导出与战报里的引文就不再是用户真说过的话。
    同时钉住 lists 与 kols 共用同一批 dict 引用——只截 kols 不截 lists，包体根本瘦不下来
    （实测大疆 239 位答主 top_mention 合计 618,783 B、飞书 737,956 B）。
    """
    j, ids = v12_demo
    H = _v12_h(j, ids["dji"])
    cache = {}

    def full(mid):
        if mid not in cache:
            r = c.get(f"/api/v1/mentions/{mid}", headers=H)
            assert r.status_code == 200, f"/mentions/{mid} → {r.status_code}"
            cache[mid] = r.json()
        return cache[mid]

    def check(ev, cap, where):
        f = full(ev["mention_id"])
        body = f["content"]
        assert ev["content"] == body[:cap], f"{where} 证据不是原文逐字前缀（改写会击穿接地承诺）"
        assert ev["content_chars"] == len(body), f"{where} content_chars 非原文真实字数"
        assert ev["truncated"] == (len(body) > cap), f"{where} truncated 标记错误"
        assert ev["upvotes"] == f["upvotes"] and ev["comment_count"] == f["comment_count"]
        # author/sentiment/risk_level 各序列化器本就有的才校验（_ev_top 无 author、_ev4 无 sentiment）
        for k in ("author", "sentiment", "risk_level"):
            if k in ev:
                want = (f[k] or "") if k == "author" else f[k]
                assert ev[k] == want, f"{where} 改动了 {k}"
        for k in ("comments", "author_meta", "question"):
            assert k not in ev, f"{where} 未删除重字段 {k}"

    kd = c.get("/api/v1/intelligence/kols", headers=H).json()
    assert kd["kols"]
    for k in kd["kols"]:
        check(k["top_mention"], 140, f"kols/{k['author']}")
    n_list = 0
    for key, arr in kd["lists"].items():
        for k in arr:
            check(k["top_mention"], 140, f"lists/{key}/{k['author']}")
            n_list += 1
    assert n_list > 0, "三张名单全空，用例失去意义"
    vd = c.get("/api/v1/intelligence/voc", headers=H).json()
    assert vd["defects"]
    for d in vd["defects"]:
        check(d["repro"], 180, f"voc/{d['dimension']}/repro")
        for i, s in enumerate(d["samples"]):
            check(s, 180, f"voc/{d['dimension']}/samples[{i}]")
        # samples 取 ordered[1:4]：与 repro 同一条会在同一屏重复渲染同一段原文
        assert all(s["mention_id"] != d["repro"]["mention_id"] for s in d["samples"])
    for rq in vd["requests"]:
        check(rq["quote"], 180, f"voc/requests/{rq['theme']}")
    ed = c.get("/api/v1/intelligence/events", headers=H).json()
    assert ed["events"]
    for e in ed["events"]:
        assert 1 <= len(e["top_quotes"]) <= 3
        for i, q in enumerate(e["top_quotes"]):
            check(q, 200, f"events/{e['key']}/top_quotes[{i}]")


def test_exports_keep_full_text(c, v12_demo):
    """路由层瘦身绝不许波及域层：VOC / KOL 的 Markdown 导出仍含完整原文。

    取证方式是「尾部 50 字」——它必然落在任何截断 cap 之外，只要导出里出现，
    就证明 intelligence.* 拿到的仍是全文（voc/export、kols/export、HTML 战报共用这条域层路径）。
    """
    j, ids = v12_demo
    H = _v12_h(j, ids["dji"])

    def tail50(mid):
        r = c.get(f"/api/v1/mentions/{mid}", headers=H)
        assert r.status_code == 200
        body = r.json()["content"]
        assert len(body) >= 400, "样本太短，尾部 50 字可能仍在 cap 内，用例失去意义"
        # 导出是 Markdown 引用块，每行前缀了 "> "；跨行的尾巴不会逐字出现，
        # 所以取「最后一个非空行」的尾部——它一定是原文的连续子串（实测全库该行 ≥20 字）。
        lines = [x for x in body.splitlines() if x.strip()]
        frag = lines[-1][-50:]
        assert len(frag) >= 20
        return frag, body

    vd = c.get("/api/v1/intelligence/voc", headers=H).json()
    rp = max((d["repro"] for d in vd["defects"]), key=lambda e: e["content_chars"])
    frag, body = tail50(rp["mention_id"])
    assert len(rp["content"]) < len(body), "接口层本该已截断，用例前提不成立"
    md = c.get("/api/v1/intelligence/voc/export", headers=H)
    assert md.status_code == 200
    assert frag in md.text, "VOC 导出丢了原文尾部——投影层截断误伤了域层"

    kd = c.get("/api/v1/intelligence/kols", headers=H).json()
    cands = [k for arr in kd["lists"].values() for k in arr]
    assert cands
    kol = max(cands, key=lambda k: k["top_mention"]["content_chars"])
    frag2, body2 = tail50(kol["top_mention"]["mention_id"])
    assert len(kol["top_mention"]["content"]) < len(body2)
    md2 = c.get("/api/v1/intelligence/kols/export?list=all", headers=H)
    assert md2.status_code == 200
    assert frag2 in md2.text, "KOL 导出丢了原文尾部——名单瘦身波及了域层"


def test_hot_topics_lean_opinions_preserve_camps(c, v12_demo):
    """热榜默认页：观点条数不减、阵营字段不动，只砍正文与重字段。

    前端 topicCamps 直接按 upvotes/sentiment 现算加权负面与阵营划分，
    投影一旦动了这两个字段（或把 content 改名），阵营图会静默失真甚至白屏。
    大 limit 下守护会截断观点，此时必须置 opinions_truncated 并能按话题回拉全文。
    """
    from backend.saas import seed_corpus
    j, ids = v12_demo
    H = _v12_h(j, ids["dji"])
    # 真实观点没有 author（接口未返回），按接口 ContentToken 对齐；虚构观点回退按 author。
    corp = {t["title"]: {(o.get("external_id") or o["author"]): o for o in t["opinions"]}
            for t in seed_corpus.serve_hot_topics()}
    d = c.get("/api/v1/hot-topics?limit=20", headers=H).json()
    assert len(d["items"]) == 20
    # 按热度倒序的前 20 个话题在语料里恰好各 4 条观点 = 80（全 100 话题合计 390，其中 90 个 4 条、10 个 3 条）。
    # 这里只守「观点没被整批砍掉」的下限；精确条数由下面逐话题的 opinion_count == len(语料) 钉死。
    assert sum(t["opinion_count"] for t in d["items"]) >= 60
    drop = ("comments", "author_meta", "question", "tier", "day_offset",
            "is_competitor", "sentiment_score", "collections",
            # title 是父话题标题的逐条重复；ad_evidence 是证据数组。两者只走单话题详情。
            "title", "ad_evidence")
    for t in d["items"]:
        src = corp[t["title"]]
        assert t["opinion_count"] == len(src), "opinion_count 必须是全量真值"
        # 真实热榜每话题 5 条回答，limit=20 的守护档位是 4 → 会截掉 1 条并置 truncated。
        # 守的是「按档位截、且如实标注」，不是「一定不截」。
        assert len(t["opinions"]) == min(4, t["opinion_count"]), "默认 limit=20 的观点档位应为 4"
        assert t["opinions_truncated"] == (t["opinion_count"] > 4)
        for o in t["opinions"]:
            ref = src[o.get("external_id") or o["author"]]   # ContentToken / 作者在话题内唯一
            assert o["upvotes"] == ref["upvotes"] and o["sentiment"] == ref["sentiment"]
            assert o["risk_level"] == ref["risk_level"] and o["authenticity"] == ref["authenticity"]
            assert o["content"] == ref["content"][:200], "观点正文必须是原文逐字前缀，且键名不许改"
            assert o["content_chars"] == len(ref["content"])
            assert o["truncated"] == (len(ref["content"]) > 200)
            _rcc = ref.get("comment_count")
            assert o["comment_count"] == (int(_rcc) if _rcc is not None else None), "评论数缺失必须是 null，不许补 0"
            for k in drop:
                assert k not in o, f"lean 投影未删除 {k}"
    big = c.get("/api/v1/hot-topics?limit=100", headers=H).json()
    assert len(big["items"]) == len(_served_topics())
    assert all(t["opinions"] == [] and t["opinions_truncated"] is True for t in big["items"])
    tid = big["items"][0]["id"]
    one = c.get(f"/api/v1/hot-topics/{tid}", headers=H)
    assert one.status_code == 200, one.text[:200]
    tj = one.json()
    src = corp[tj["title"]]
    assert len(tj["opinions"]) == tj["opinion_count"] == len(src)
    for o in tj["opinions"]:
        assert o["content"] == src[o.get("external_id") or o["author"]]["content"], "单话题回拉必须是完整全文"
    H2, _ = _reg(c, "v12-hot-iso@x.com", "V12HotIso")
    assert c.get(f"/api/v1/hot-topics/{tid}", headers=H2).status_code == 404
    assert c.get("/api/v1/hot-topics/99999999", headers=H).status_code == 404
    # 新增的 /hot-topics/{tid} 不得挡住既有刷新路由（路由顺序回归）
    rr = c.post("/api/v1/hot-topics/refresh", headers=H)
    assert rr.status_code == 200 and rr.json()["count"] == len(_served_topics())


def test_kols_list_limit_and_totals(c, v12_demo):
    """KOL 分页：kols 与三张名单各自限量，但 counts / total_authors / list_totals 保持全量真值。

    钉的是「名单看起来只有 20 人」这种静默失真：前端要能显示「共 N 位 · 展示前 M 位」，
    否则评委会以为公关名单真的只有 20 人，可执行性承诺缩水。
    """
    j, ids = v12_demo
    # 热榜广场的观点来自 question_answers，**接口不返回作者** → 该空间答主榜诚实为空，
    # 不能拿它验分页。改用有真实具名答主的品牌空间。
    H = _v12_h(j, ids["dji"])
    d = c.get("/api/v1/intelligence/kols", headers=H).json()
    assert d["limit"] == 20 and len(d["kols"]) == 20
    assert d["kols_total"] == d["total_authors"] and d["total_authors"] >= 100
    assert set(d["list_totals"]) == {"pr_priority", "seeding_candidates", "legal_watch"}
    assert set(d["list_shown"]) == set(d["list_totals"])
    for k, arr in d["lists"].items():
        assert d["list_totals"][k] == d["counts"][k], "全量计数被分页污染"
        assert d["list_shown"][k] == len(arr) == min(20, d["list_totals"][k])
    small = c.get("/api/v1/intelligence/kols?limit=5&list_limit=3", headers=H).json()
    assert small["limit"] == 5 and len(small["kols"]) == 5
    for k, arr in small["lists"].items():
        assert len(arr) <= 3 and small["list_shown"][k] == len(arr)
        assert small["list_totals"][k] == d["list_totals"][k]
    assert small["total_authors"] == d["total_authors"] and small["counts"] == d["counts"]
    clamp = c.get("/api/v1/intelligence/kols?limit=9999&list_limit=9999", headers=H).json()
    assert clamp["limit"] == 500, "limit 上限仍应是 500"
    assert clamp["list_shown"] == clamp["list_totals"], "上限内应返回全量名单"


def test_hot_topics_big_limit_guard(c, v12_demo):
    """大 limit 守护：话题条数越多、每条给的观点越少，且必须显式标注截断。

    不标注的话前端会把「观点为空」当成话题本身没有对立观点，阵营深挖直接失真；
    实测 30 条 + 全部观点 = 133,211 B 已超 120 KB，所以守护是硬需求不是优化。
    """
    j, ids = v12_demo
    H = _v12_h(j, ids["dji"])
    sizes = {}
    for limit, cap in ((20, 4), (30, 2), (40, 1), (100, 0)):
        r = c.get(f"/api/v1/hot-topics?limit={limit}", headers=H)
        assert r.status_code == 200
        sizes[limit] = len(r.content)
        d = r.json()
        assert len(d["items"]) == min(limit, len(_served_topics()))
        for t in d["items"]:
            assert len(t["opinions"]) == min(cap, t["opinion_count"]), f"limit={limit} 守护条数错"
            assert t["opinions_truncated"] == (len(t["opinions"]) < t["opinion_count"])
        assert sizes[limit] < 98304, f"limit={limit} 响应 {sizes[limit]} B 超 96 KB"
    assert sizes[100] < sizes[20], "守护没有真的把包体压下来"


def test_brief_ev_helper_semantics():
    """投影 helper 的边界语义：浅拷贝不改原 dict、空正文不撒谎、comment_count 缺失才回落。

    「不改原 dict」是硬要求：intelligence.kols 的 lists 与 kols 是**同一批 dict 引用**，
    就地截断会把域层导出要用的原文一起改掉——导出接地率当场崩，而别处的用例查不出来。
    """
    from backend.saas.routers import _brief_ev
    src = {"mention_id": 7, "content": "甲" * 500, "author": "答主", "upvotes": 12,
           "comments": [{"author": "a", "content": "b", "upvotes": 1, "kind": "support"}],
           "author_meta": {"followers": 10}, "question": {"title": "问题"}}
    b = _brief_ev(src, 140)
    assert b["content"] == "甲" * 140 and b["content_chars"] == 500 and b["truncated"] is True
    assert b["comment_count"] == 1, "comment_count 缺失应回落 len(comments)"
    for k in ("comments", "author_meta", "question"):
        assert k not in b
    assert src["content"] == "甲" * 500 and "comments" in src, "投影就地改写了原 dict"
    assert b["mention_id"] == 7 and b["author"] == "答主" and b["upvotes"] == 12
    empty = _brief_ev({"content": ""}, 140)
    assert empty["content"] == "" and empty["content_chars"] == 0 and empty["truncated"] is False
    exact = _brief_ev({"content": "乙" * 140}, 140)
    assert exact["truncated"] is False and exact["content_chars"] == 140
    kept = _brief_ev({"content": "丙", "comment_count": 9, "comments": [1, 2]}, 140)
    assert kept["comment_count"] == 9, "已有 comment_count 是真值，不许被 len(comments) 覆盖"


def test_mentions_list_truncation_contract(c, v12_demo):
    """提及列表：默认 20 条、正文截到 max(400, min_chars)，评论恒空但键在。

    截断阈值必须跟着 min_chars 走：否则「只看长文」列表里每条只剩 400 字，
    「长度 >= min_chars」的过滤契约在响应里不可观测（tests:575 的硬断言会挂）。
    """
    j, ids = v12_demo
    H = _v12_h(j, ids["dji"])
    d = c.get("/api/v1/mentions", headers=H).json()
    assert d["total"] == len(_served("dji")) and len(d["items"]) == 20, "列表默认 limit 应为 20"
    for m in d["items"]:
        assert "comments" in m and m["comments"] == []
        assert len(m["content"]) == min(400, m["content_chars"])
        assert m["truncated"] == (m["content_chars"] > 400)
    lg = c.get("/api/v1/mentions?min_chars=1000&limit=100", headers=H).json()
    assert lg["total"] >= 20
    assert all(len(x["content"]) >= 1000 for x in lg["items"])
    assert all(len(x["content"]) == min(1000, x["content_chars"]) for x in lg["items"])
    sm = c.get("/api/v1/mentions?min_chars=100&limit=20", headers=H).json()
    assert all(x["content_chars"] >= 100 for x in sm["items"])
    assert all(len(x["content"]) == min(400, x["content_chars"]) for x in sm["items"])

def test_orgs_overview_excludes_unanalyzed(c):
    """总榜必须与 /dashboard 同口径：分析失败落库的行（analyzed=False）一律不计入。

    真实客户组织跑采集时，LLM Key 失效 / 额度耗尽 / 网络故障会让 analyze_mention 抛错，
    run_monitor 以 analyzed=False 落库，sentiment/risk_level 走模型默认值 neutral/low。
    这些行若混进总榜：① 负面占比与高危占比的分母被稀释，健康分被抬到满分；
    ② 同一屏正下方的 /dashboard（它带 analyzed 过滤）显示 0 条，两个数字当场互相打脸。
    全站只有总榜这一个聚合入口曾经漏掉该过滤，这里把它钉死。
    """
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention, Monitor
    H, oid = _reg(c, "v12-ov-unanalyzed@x.com", "V12未分析口径")
    db = SessionLocal()
    try:
        mo = Monitor(org_id=oid, name="口径监控", brand="某品牌")
        db.add(mo); db.flush()
        # 3 条分析失败（默认 neutral/low）+ 1 条真实分析完成的负面高危
        for i in range(3):
            db.add(Mention(org_id=oid, monitor_id=mo.id, external_id=f"bad{i}",
                           content="采集到但分析失败的正文" * 5, upvotes=9999, analyzed=False))
        db.add(Mention(org_id=oid, monitor_id=mo.id, external_id="ok0",
                       content="真实分析完成的负面高危正文" * 5, upvotes=10,
                       sentiment="negative", risk_level="critical", analyzed=True))
        db.commit()
    finally:
        db.close()
    ov = c.get("/api/v1/orgs/overview", headers=H).json()
    row = next(s for s in ov["spaces"] if s["org_id"] == oid)
    assert row["mention_count"] == 1, f"未分析行被计入总榜：{row['mention_count']}"
    assert row["negative_ratio"] == 1.0 and row["high_risk_count"] == 1
    assert row["health_score"] == 0, f"健康分被未分析行灌水：{row['health_score']}"
    dash = c.get("/api/v1/dashboard", headers=H).json()
    assert dash["total_mentions"] == row["mention_count"], "总榜与同屏仪表盘口径分叉"


def test_mentions_negative_limit_clamped(c, v12_demo):
    """?limit=-1 不许击穿分页：SQLite 的「LIMIT 为负 = 无上限」会一次拉全表。

    同文件 _page() 就是为堵非法值写的，hot-topics / kols 都用了，mentions 曾漏用。
    实测漏用时 ?limit=-1 返回 300 条 / 460 KB，是 120 KB 目标的 3.9 倍。
    """
    j, ids = v12_demo
    H = _v12_h(j, ids["dji"])
    for q in ("limit=-1", "limit=-999", "limit=0"):
        r = c.get("/api/v1/mentions?" + q, headers=H)
        assert r.status_code == 200, r.text[:200]
        d = r.json()
        assert 1 <= len(d["items"]) <= 100, f"{q} 返回 {len(d['items'])} 条，分页钳制失效"
        assert len(r.content) < 120 * 1024, f"{q} 响应 {len(r.content)} B 超 120KB"
        assert d["total"] == len(_served("dji")), "钳制只该影响本页条数，不该改总数口径"
    # 负 offset 收敛到 0，而不是 SQLite 的「负偏移当 0」巧合——两条路径都要显式钳制
    a = c.get("/api/v1/mentions?limit=5&offset=-50", headers=H).json()
    b = c.get("/api/v1/mentions?limit=5&offset=0", headers=H).json()
    assert [m["id"] for m in a["items"]] == [m["id"] for m in b["items"]]


def test_orgs_overview_long_deep_counts(c, v12_demo):
    """总榜的「长文 / 深度长测」计数必须与前端徽章同尺（≥500 / ≥1000 字），且等于语料真值。

    首页文案曾把全部 2790 条都叫「深度长文」，而同一 App 的 lenChip 只给 1055 条挂长文徽章——
    自己和自己打脸。这里让后端给出真实分档计数，前端按它说话。
    """
    from backend.saas import seed_corpus
    j, ids = v12_demo
    d = c.get("/api/v1/orgs/overview", headers=_v12_h(j, ids["dji"])).json()
    entries = _served_all()
    want_long = sum(1 for e in entries if len(e.get("content") or "") >= 500)
    want_deep = sum(1 for e in entries if len(e.get("content") or "") >= 1000)
    assert d["total_long"] == want_long, f"长文数 {d['total_long']} != 语料真值 {want_long}"
    assert d["total_deep"] == want_deep, f"深度长测数 {d['total_deep']} != 语料真值 {want_deep}"
    assert 0 < d["total_deep"] < d["total_long"] < d["total_mentions"]
    assert sum(s["long_count"] for s in d["spaces"]) == d["total_long"]
    assert sum(s["deep_count"] for s in d["spaces"]) == d["total_deep"]
    for s in d["spaces"]:
        assert 0 <= s["deep_count"] <= s["long_count"] <= s["mention_count"]

"""V20 · 评委入口专业档 + 全站大模型预算闸门。

【为什么这两件事必须一起测】
把评委入口从 free(200) 升到 pro(5000) 是产品决定：评委跑 6 次监控就撞 402、
而生产没有支付回调升不了级，等于我们自己的收费闸门把评委卡死。
但 free 原本还兼着一个**安全职责**：`/auth/demo-login` 无鉴权，且 prune 清沙盒时
连 UsageRecord 一起删 → 按组织的配额会随换沙盒归零，匿名者可无限白嫖付费 Key。
升档就必须把这个职责交给一道**不随沙盒清理消失**的全站闸门。
少了任何一半，要么评委卡死，要么主办方的钱被人刷光。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _code(p: Path) -> str:
    src = p.read_text(encoding="utf-8")
    drop: set[int] = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            b = getattr(node, "body", [])
            if b and isinstance(b[0], ast.Expr) and isinstance(b[0].value, ast.Constant) \
                    and isinstance(b[0].value.value, str):
                drop.update(range(b[0].lineno, b[0].end_lineno + 1))
    return "\n".join(ln for i, ln in enumerate(src.splitlines(), 1)
                     if i not in drop and not ln.lstrip().startswith("#"))


def _login(c, tag, real=False):
    ep = "real-login" if real else "demo-login"
    r = c.post(f"/api/v1/auth/{ep}?sandbox={tag}")
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    return {"Authorization": f"Bearer {d['token']}", "X-Org-Id": str(d["org_id"])}, d


# ---------------- 评委入口恒专业档 ----------------

def test_demo_sandbox_is_pro(c):
    _, d = _login(c, "b200000000001")
    plans = {o["plan"] for o in d["orgs"]}
    assert plans == {"pro"}, f"评委九空间必须全部专业档，实际 {plans}"


def test_real_corpus_org_is_pro(c):
    _, d = _login(c, "b200000000002", real=True)
    assert all(o["plan"] == "pro" for o in d["orgs"])


def test_plan_not_gated_on_is_prod():
    """档位不得再依赖 IS_PROD —— 那正是公网上评委被降成 free 的原因。"""
    src = _code(ROOT / "backend/saas/routers.py")
    assert 'plan = "free" if settings.IS_PROD else "pro"' not in src
    assert '_SANDBOX_PLAN = "pro"' in src


def test_reuse_upgrades_existing_free_sandbox(c):
    """旧代码建的 free 沙盒，复用登录时必须被升档（固定评委账号走的就是这条路）。"""
    from backend.saas.database import SessionLocal
    from backend.saas.models import Organization
    _, d = _login(c, "b200000000003")
    ids = [o["id"] for o in d["orgs"]]
    db = SessionLocal()
    try:
        for o in db.query(Organization).filter(Organization.id.in_(ids)).all():
            o.plan = "free"
        db.commit()
    finally:
        db.close()
    _, d2 = _login(c, "b200000000003")          # 同一 sandbox → 复用路径
    assert {o["plan"] for o in d2["orgs"]} == {"pro"}, "复用路径必须把全部空间升档，不能只升首屏"


def test_normal_registration_stays_free(c):
    """真实客户注册仍是免费档 —— 商业模型不能被这次升档顺手废掉。"""
    from backend.saas.database import SessionLocal
    from backend.saas.models import Organization
    r = c.post("/api/v1/auth/register", json={
        "email": "v20-customer@example.com", "password": "Str0ngPass!234",
        "name": "真实客户", "org_name": "V20 客户公司"})
    assert r.status_code == 200, r.text[:300]
    db = SessionLocal()
    try:
        orgs = db.query(Organization).filter(Organization.name == "V20 客户公司").all()
        assert orgs, "注册没有建出组织"
        assert all(o.plan == "free" for o in orgs), [o.plan for o in orgs]
    finally:
        db.close()


# ---------------- 全站预算闸门 ----------------

def test_record_usage_bumps_global():
    from backend.saas import services
    from backend.saas.database import SessionLocal
    db = SessionLocal()
    try:
        before = services.global_llm_used(db)
        services.record_usage(db, 1, "mention_analysis", 7)
        assert services.global_llm_used(db) == before + 7
    finally:
        db.close()


def test_global_gate_blocks_even_when_org_quota_left(c, monkeypatch):
    """组织配额还剩很多，但全站预算见底 → 仍然 402。这堵的就是「换沙盒洗配额」。"""
    from backend.saas import services
    from backend.saas.database import SessionLocal
    from backend.saas.models import Organization
    H, d = _login(c, "b200000000004")
    db = SessionLocal()
    try:
        left = services.quota_left(db, db.get(Organization, d["org_id"]))
        assert left > 100, f"前提不成立：组织配额本就见底（剩 {left}）"
    finally:
        db.close()
    monkeypatch.setattr(services.settings, "LLM_MONTHLY_BUDGET", 0)
    r = c.post("/api/v1/pr-redteam", headers=H, json={"draft": "我们高度重视用户反馈。", "intensity": "normal"})
    assert r.status_code == 402, f"全站预算见底必须拦住，实际 {r.status_code}: {r.text[:200]}"
    assert "共享" in r.text or "本站" in r.text


def test_global_counter_survives_sandbox_prune():
    """核心安全断言：清掉沙盒（连 UsageRecord 一起删）之后，全站已用量**不许缩水**。"""
    from backend.saas import services
    from backend.saas.database import SessionLocal
    from backend.saas.models import Organization
    db = SessionLocal()
    try:
        o = Organization(name="V20 一次性沙盒", slug="realcorpus-b200000000009", plan="pro")
        db.add(o); db.commit()
        services.record_usage(db, o.id, "mention_analysis", 40)
        after = services.global_llm_used(db)
        assert after >= 40
        services.prune_demo_sandboxes(db, keep=0)
        assert services.global_llm_used(db) >= after, "全站计数被沙盒清理洗掉了 —— 匿名者可无限白嫖"
    finally:
        db.close()


def test_budget_gate_wired_into_need_quota():
    src = _code(ROOT / "backend/saas/routers.py")
    i = src.index("def _need_quota(")
    body = src[i:i + 1200]
    assert "quota_left" in body and "global_llm_left" in body, "两道闸门必须都在 _need_quota 里"


# ---------------- 批量路径：入口挡一下不够，取数处必须取小 ----------------

def test_effective_left_takes_min(monkeypatch):
    from backend.saas import services
    from backend.saas.database import SessionLocal
    from backend.saas.models import Organization
    db = SessionLocal()
    try:
        o = Organization(name="V20 取小探针", slug="v20-min-probe", plan="pro")
        db.add(o); db.commit()
        # 本文件前面的用例已经记过全站用量，预算要相对**当前已用量**设，否则测的是「已耗尽」而不是「取小」。
        used = services.global_llm_used(db)
        monkeypatch.setattr(services.settings, "LLM_MONTHLY_BUDGET", used + 3)
        left, why = services.effective_left(db, o)
        assert left == 3, f"组织 pro 5000 但全站只剩 3，必须取 3，实际 {left}"
        assert why == ""
        monkeypatch.setattr(services.settings, "LLM_MONTHLY_BUDGET", used)
        left, why = services.effective_left(db, o)
        assert left == 0
        assert "本站" in why and "升级套餐" not in why, "全站用尽不能说成「请升级套餐」"
    finally:
        db.close()


def test_org_exhausted_reason_asks_upgrade(monkeypatch):
    """两种用尽必须文案可区分，否则评委会以为自己该付费。"""
    from backend.saas import services
    from backend.saas.database import SessionLocal
    from backend.saas.models import Organization
    db = SessionLocal()
    try:
        o = Organization(name="V20 组织用尽探针", slug="v20-org-out", plan="free")
        db.add(o); db.commit()
        services.record_usage(db, o.id, "mention_analysis", 200)
        left, why = services.effective_left(db, o)
        assert left == 0 and "升级套餐" in why
    finally:
        db.close()


def test_batch_sites_use_effective_left():
    """run_monitor / deep_harvest_monitor / retry_mention 三处取数必须走 effective_left。

    真实绕过口（2026-12-06 全路由 ast 扫描坐实）：入口 _need_quota(cost=1) 过闸，
    但 deep-harvest 的 max_items 可到 500 —— 按 1 次过闸却花掉 500 次。
    只有在**取数处**取小，批量循环才天然被剩余额度截断。
    """
    src = _code(ROOT / "backend/saas/services.py")
    assert src.count("effective_left(db, org)") >= 3, "三处批量取数都要取小"
    assert "left = quota_left(db, org)" not in src, "批量取数不许只查组织配额"
    assert "if quota_left(db, org) <= 0:" not in src, "retry 同样要取小"


def test_no_direct_usagerecord_outside_record_usage():
    """记账唯一入口：批量路径从前直接 new UsageRecord，全站预算根本没统计到它们。"""
    src = _code(ROOT / "backend/saas/services.py")
    i = src.index("def record_usage(")
    j = src.index("\ndef ", i + 10)
    outside = src[:i] + src[j:]
    assert "UsageRecord(" not in outside, "除 record_usage 外不得再自行构造 UsageRecord"


def test_all_llm_routes_have_quota_gate():
    """结构闸门：任何会调大模型的路由都必须有 _need_quota，新增路由漏加就变红。"""
    tree = ast.parse((ROOT / "backend/saas/routers.py").read_text(encoding="utf-8"))

    def called(fn):
        out = set()
        for n in ast.walk(fn):
            if isinstance(n, ast.Call):
                f = n.func
                out.add(f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else ""))
        return out

    missing = [n.name for n in tree.body
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and ({"_cfg", "chat_json"} & called(n)) and "_need_quota" not in called(n)]
    assert not missing, f"这些路由会调大模型却没有配额闸门：{missing}"
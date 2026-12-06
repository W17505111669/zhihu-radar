"""V15 固定评委测试账号：官方交付清单「设有登录功能时同步提供测试账号密码」的落地闸门。

背景（真实约束，不是预防性洁癖）：
- 云托管容器磁盘是**临时盘**且缩容到零，部署时手工注册一次的账号会在下次冷启动后消失；
- 沙盒 prune 只保留最近 20 套，而启动时重建的固定账号 org id 最老，**不豁免就会被第 21 个评委清掉**。

这些用例只跑进程内 TestClient 与纯函数，不打公网、不调知乎/大模型、不读 .env。
"""
import pytest


@pytest.fixture()
def prod(monkeypatch):
    """把生产判定打在 **routers 实际持有的那个 settings 对象** 上。

    坑（全套跑才暴露，单文件跑看不到）：test_v14_deploy 会 importlib.reload(config)，
     reload 之后 config.settings 是**新对象**，而 routers.settings 仍指向 import 时绑定的旧对象。
    只 patch config.settings 等于没 patch，ensure_fixed_judge 会按开发模式直接 return，
    账号一个都不建 —— 表现为 401 / 0 组织，而不是断言写错。
    """
    from backend.saas import routers as R
    from backend.saas import config as cfg
    monkeypatch.setattr(R.settings, "IS_PROD", True)
    if cfg.settings is not R.settings:
        monkeypatch.setattr(cfg.settings, "IS_PROD", True)
    return R.settings


def test_judge_tag_matches_demo_sandbox_contract():
    """tag 必须落在 demo-login 的 [a-f0-9]{8,32} 契约内，否则会被当成非法输入换成随机 tag，
    公布的邮箱与实际落库邮箱对不上。"""
    import re
    from backend.saas import routers as R
    assert re.fullmatch(r"[a-f0-9]{8,32}", R.JUDGE_TAG)
    assert R.JUDGE_EMAIL == f"judge+{R.JUDGE_TAG}@brandradar.demo"
    assert len(R.JUDGE_PASSWORD) >= 12


def test_ensure_fixed_judge_is_noop_outside_production(monkeypatch):
    """开发环境调用必须是**真 no-op**：既不新建，也不改动已有账号的口令/启用态。

    注意断言方式：测试库 %TEMP%/radar_test.db **跨 pytest 进程保留**，
    上一轮跑过的用例可能已经建过这个账号。所以不能断言「账号不存在」，
    必须断言「调用前后完全一致」——这才是 no-op 的真实契约。
    """
    from backend.saas import routers as R
    from backend.saas.database import SessionLocal
    from backend.saas.models import User
    from sqlalchemy import select
    monkeypatch.setattr(R.settings, "IS_PROD", False)   # 同 prod 夹具：patch routers 持有的对象

    def snapshot():
        db = SessionLocal()
        try:
            u = db.execute(select(User).where(User.email == R.JUDGE_EMAIL)).scalar_one_or_none()
            return None if u is None else (u.id, u.password_hash, u.is_active)
        finally:
            db.close()

    before = snapshot()
    R.ensure_fixed_judge()
    assert snapshot() == before


def test_fixed_judge_can_login_with_published_password(prod):
    """启动预置后，用公布的邮箱+口令走真实 /auth/login 必须拿到 token，
    且该 token 能读到已落库的演示语料（不是空壳账号）。"""
    from fastapi.testclient import TestClient
    from backend.saas.main import app
    from backend.saas import routers as R
    R.ensure_fixed_judge()
    with TestClient(app) as cl:
        r = cl.post("/api/v1/auth/login", json={"email": R.JUDGE_EMAIL, "password": R.JUDGE_PASSWORD})
        assert r.status_code == 200, r.text
        tok = r.json()["token"]
        m = cl.get("/api/v1/mentions?limit=1", headers={"Authorization": "Bearer " + tok})
        assert m.status_code == 200
        assert m.json()["total"] >= 300


def test_fixed_judge_is_idempotent(prod):
    """连续两次预置不得重复建组织（否则九空间下拉会出现重影，且沙盒数被自己撑爆）。"""
    from backend.saas import routers as R
    from backend.saas.database import SessionLocal
    from backend.saas.models import Organization
    from sqlalchemy import select, func
    R.ensure_fixed_judge()
    db = SessionLocal()
    try:
        n1 = db.execute(select(func.count(Organization.id))
                        .where(Organization.slug.like(f"%-{R.JUDGE_TAG}"))).scalar()
    finally:
        db.close()
    R.ensure_fixed_judge()
    db = SessionLocal()
    try:
        n2 = db.execute(select(func.count(Organization.id))
                        .where(Organization.slug.like(f"%-{R.JUDGE_TAG}"))).scalar()
    finally:
        db.close()
    assert n1 == n2 == 9


def test_prune_never_removes_the_fixed_judge_sandbox(prod):
    """即使 keep=0（比线上 20 更极端），固定账号的组织与成员资格也必须原样保留。"""
    from backend.saas import routers as R, services
    from backend.saas.database import SessionLocal
    from backend.saas.models import Organization, User
    from sqlalchemy import select, func
    R.ensure_fixed_judge()
    db = SessionLocal()
    try:
        services.prune_demo_sandboxes(db, keep=0)
        db.commit()
        n = db.execute(select(func.count(Organization.id))
                       .where(Organization.slug.like(f"%-{R.JUDGE_TAG}"))).scalar()
        u = db.execute(select(User).where(User.email == R.JUDGE_EMAIL)).scalar_one()
        assert n == 9
        assert u.is_active is True
    finally:
        db.close()


def test_startup_does_no_seeding_and_login_provisions_lazily():
    """预置必须**完全离开启动路径**，改由首次登录惰性触发。

    契约演进（两次实测，不是拍脑袋）：
    - v15 初版把预置放在 startup 同步路径 → 冷启动首访连吃 503。
    - 改成后台 daemon 线程后 **2026-12-06 03:06 复测仍是 76s 才首个 200**
      （t+30.3/63.5/72.8 三个 503）。后台线程 ≠ 不阻塞：建 9 组织 + 灌首屏语料 + 两次 bcrypt
      在 0.5 核上通过 GIL 争用拖慢健康检查，平台照样判没就绪。
    - 现在启动只建表；账号在评委真正用公布口令登录的那一刻才建，口令同事务生效。
    """
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    t = (root / "backend/saas/main.py").read_text(encoding="utf-8")
    i = t.index("@app.on_event(\"startup\")")
    block = t[i:i + 1200]
    assert "threading.Thread(target=ensure_fixed_judge" not in block, "启动路径不得再起预置线程"
    assert "\n    ensure_fixed_judge()" not in block, "不得在 startup 同步调用预置"

    r = (root / "backend/saas/routers.py").read_text(encoding="utf-8")
    j = r.index("def login(")
    body = r[j:r.index("\n@api.", j + 10)]
    assert "b.email == JUDGE_EMAIL" in body and "ensure_fixed_judge()" in body, "登录必须惰性预置"
    assert body.index("ensure_fixed_judge()") < body.index("verify_password(b.password"), "预置必须在口令校验之前"


def test_lazy_judge_login_works_on_a_fresh_database(prod):
    """账号不存在时，直接用公布口令登录必须成功（这才是评委的真实路径）。"""
    from fastapi.testclient import TestClient
    from backend.saas.main import app
    from backend.saas import routers as R
    from backend.saas.database import SessionLocal
    from backend.saas.models import User
    from sqlalchemy import select
    db = SessionLocal()
    try:
        u = db.execute(select(User).where(User.email == R.JUDGE_EMAIL)).scalar_one_or_none()
        if u is not None:                       # 测试库跨进程保留：先停用+改口令，模拟冷启动后的空盘
            u.is_active = False
            u.password_hash = R.hash_password("not-the-published-one")
            db.commit()
    finally:
        db.close()
    with TestClient(app) as cl:
        r = cl.post("/api/v1/auth/login", json={"email": R.JUDGE_EMAIL, "password": R.JUDGE_PASSWORD})
        assert r.status_code == 200, r.text
        assert r.json()["token"]
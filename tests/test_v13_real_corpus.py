"""真实采集语料入口的回归测试：真实链接、缺失保真、幂等、与离线演示严格分离。"""
from sqlalchemy import select

from backend.saas import real_corpus
from backend.saas.database import SessionLocal
from backend.saas.models import Mention


def test_real_corpus_doc_is_all_real_links():
    """随包真实语料的每一条都必须有真实知乎链接 —— 这是它与离线演示的根本分界。"""
    assert real_corpus.available(), "提交包必须随附真实采集语料"
    s = real_corpus.stats()
    assert s["total"] > 0
    assert s["real_url"] == s["total"], "真实语料里出现无链接条目"
    assert s["long"] > 0 and s["deep"] > 0
    assert s["max_chars"] >= 1000


def test_real_login_seeds_and_is_idempotent(c):
    tag = "abcdef0123456789"
    r1 = c.post(f"/api/v1/auth/real-login?sandbox={tag}")
    assert r1.status_code == 200, r1.text
    j1 = r1.json()
    assert j1["real"] is True and j1["corpus_total"] > 0
    H = {"Authorization": f"Bearer {j1['token']}", "X-Org-Id": str(j1["org_id"])}
    # 再来一次：同一 sandbox 必须复用，绝不重复入库
    j2 = c.post(f"/api/v1/auth/real-login?sandbox={tag}").json()
    assert j2["org_id"] == j1["org_id"]
    assert j2["corpus_total"] == j1["corpus_total"]
    db = SessionLocal()
    try:
        ids = db.execute(select(Mention.external_id).where(Mention.org_id == j1["org_id"])).scalars().all()
        assert len(ids) == len(set(ids)), "真实语料重复入库"
    finally:
        db.close()
    # 列表里每条都有真实链接，且质量信号齐全
    items = c.get("/api/v1/mentions?limit=100", headers=H).json()["items"]
    assert items and all(m["url"] and "zhihu.com" in m["url"] for m in items)
    assert all(m["content_type"] in ("Article", "Answer") for m in items)
    assert all(m["quality_pass"] for m in items), "真实语料应全部达 ⭐ 门槛"
    assert all(not m["is_summary"] for m in items), "真实语料是正文，不是接口摘要"


def test_real_login_quality_filter_and_org_tag(c):
    j = c.post("/api/v1/auth/real-login?sandbox=fedcba9876543210").json()
    H = {"Authorization": f"Bearer {j['token']}", "X-Org-Id": str(j["org_id"])}
    allj = c.get("/api/v1/mentions?limit=1", headers=H).json()
    q = c.get("/api/v1/mentions?quality_only=true&limit=1", headers=H).json()
    assert q["total"] == allj["total"]
    deep = c.get("/api/v1/mentions?min_chars=1000&limit=1", headers=H).json()
    assert 0 < deep["total"] < allj["total"]
    org = c.get("/api/v1/mentions?org_account=true&limit=1", headers=H).json()
    assert org["total"] <= allj["total"]      # 机构号是可选标签，不是默认过滤


def test_real_and_demo_entries_never_mix(c):
    """离线演示 url 一律留空；真实采集 url 一律真实。两条入口的数据不得互相污染。"""
    rj = c.post("/api/v1/auth/real-login?sandbox=1122334455667788").json()
    RH = {"Authorization": f"Bearer {rj['token']}", "X-Org-Id": str(rj["org_id"])}
    dj = c.post("/api/v1/auth/demo-login?sandbox=8877665544332211").json()
    DH = {"Authorization": f"Bearer {dj['token']}", "X-Org-Id": str(dj["org_id"])}
    real = c.get("/api/v1/mentions?limit=100", headers=RH).json()["items"]
    demo = c.get("/api/v1/mentions?limit=100", headers=DH).json()["items"]
    assert real and all(m["url"] for m in real)
    assert demo and all(not m["url"] for m in demo)
    assert {m["id"] for m in real}.isdisjoint({m["id"] for m in demo})
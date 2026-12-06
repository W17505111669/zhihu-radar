"""V14 溯源链路闸门：虚构行在**每一条**展示链路上都必须可区分，且绝不反向误标真实行。

判据唯一来源 quality.is_demo_row（external_id 前缀），零迁移。
这些用例覆盖后端 6 个序列化点 + 3 道白名单投影，任何一处漏键都会红。
"""
import pytest

from backend.saas import quality as Q
from backend.saas import intelligence as I
from backend.saas import real_corpus as RC
from backend.saas import routers as R
from backend.saas import seed_corpus as SC


class _Row:
    def __init__(self, eid, url=None):
        self.external_id = eid
        self.url = url


def test_is_demo_row_judgement_and_counterexamples():
    """前缀判据成立；三条看似可用的替代判据都有反例，不能用。"""
    assert Q.is_demo_row(_Row("corpus-dji-3")) is True
    assert Q.is_demo_row(_Row("demo-7-1")) is True
    assert Q.is_demo_row(_Row("206799063688")) is False
    assert Q.is_demo_row({"external_id": "corpus-x-1"}) is True
    # 反例①：真实行接口漏返 Url → url 为空但**不是**虚构
    assert Q.is_demo_row(_Row("1234567890", url=None)) is False
    # 反例②③：站外真实内容（url 非知乎、content_type 空）也不是虚构
    assert Q.is_demo_row(_Row("9876543210", url="https://example.com/a")) is False
    assert Q.is_demo_row(_Row("")) is False


def _login(c, kind, tag):
    r = c.post(f"/api/v1/auth/{kind}-login?sandbox={tag}")
    assert r.status_code == 200, r.text
    j = r.json()
    return {"Authorization": f"Bearer {j['token']}", "X-Org-Id": str(j["org_id"])}, j


def _seed_fiction(H) -> int:
    """给该组织现造**虚构对照行**，返回落库条数。

    V24 换源后 demo-login 灌的是真实语料，不能再指望它给虚构行。
    services.seed_demo 仍是虚构通道（external_id = demo-{monitor}-{i}、url 留空），
    未被换源影响，所以用它造对照 —— 否则「is_demo=True 必须被标出来」这一侧
    在所有组织上都恒为空，序列化器漏标虚构行就再也查不出来。
    """
    from sqlalchemy import select
    from backend.saas import services
    from backend.saas.database import SessionLocal
    from backend.saas.models import Monitor
    db = SessionLocal()
    try:
        mon = db.execute(select(Monitor).where(Monitor.org_id == int(H["X-Org-Id"]))).scalars().first()
        assert mon is not None
        n = services.seed_demo(db, mon)
        assert n > 0, "虚构通道必须仍能落库，否则本文件的对照侧失效"
        return n
    finally:
        db.close()


def test_mention_payload_carries_is_demo_both_ways(c):
    """两条入口现在都装真实语料 → is_demo=False 是它们的共同契约；
    True 那一侧的对照由 services.seed_demo 现造 demo- 前缀行（虚构通道未换源）。
    两侧都验，序列化器无论漏标哪一侧都会红。"""
    Hd, _ = _login(c, "demo", "prov_demo")
    Hr, _ = _login(c, "real", "prov_real")
    d = c.get("/api/v1/mentions?limit=3", headers=Hd).json()
    r = c.get("/api/v1/mentions?limit=3", headers=Hr).json()
    assert d["items"] and all(m["is_demo"] is False for m in d["items"])
    assert r["items"] and all(m["is_demo"] is False for m in r["items"])
    # 详情端点走同一个序列化器
    one = c.get(f"/api/v1/mentions/{r['items'][0]['id']}", headers=Hr).json()
    assert one["is_demo"] is False
    # 虚构侧：同一序列化器必须把 demo- 前缀行标成 True，且 url 仍留空（绝不伪造链接）
    _seed_fiction(Hd)
    f = c.get("/api/v1/mentions?limit=3&demo=true", headers=Hd).json()
    assert f["items"] and all(m["is_demo"] is True for m in f["items"])
    assert all(not m["url"] for m in f["items"])
    assert c.get(f"/api/v1/mentions/{f['items'][0]['id']}", headers=Hd).json()["is_demo"] is True


def test_notice_is_org_scoped_not_global(c):
    """来源声明按**本组织实际虚构行数**算，不引全局比例。

    换源后演示组织也是全真实 → 两个组织都该挂真实采集声明、零虚构计数。
    再用 services.seed_demo 往演示组织里造 demo- 行（虚构通道未换源）：
    此时同库的真实组织仍须零虚构声明 —— 这才真的验到「org-scoped 而非全局」。
    """
    Hd, _ = _login(c, "demo", "prov_notice_d")
    Hr, _ = _login(c, "real", "prov_notice_r")
    for H in (Hd, Hr):
        j = c.get("/api/v1/mentions?limit=1", headers=H).json()
        assert j["notice"] == RC.NOTICE and j["demo_total"] == 0 and j["page_demo"] == 0
    n = _seed_fiction(Hd)
    d = c.get("/api/v1/mentions?limit=1&demo=true", headers=Hd).json()
    assert d["notice"] == SC.DEMO_NOTICE and d["demo_total"] == n and d["page_demo"] == 1
    r = c.get("/api/v1/mentions?limit=1", headers=Hr).json()
    assert r["notice"] == RC.NOTICE and r["demo_total"] == 0 and r["page_demo"] == 0


def test_source_filter_three_states(c):
    """三态（不传=全部 / true=只看虚构 / false=只看真实）必须真的把库分区。

    换源后演示组织全真实：只看虚构必须为 0、只看真实必须等于全量。
    再造 demo- 行让三态都有非零样本，否则 demo=true 这一态在两个组织上都恒 0，
    过滤器整条坏掉也测不出来。
    """
    Hd, _ = _login(c, "demo", "prov_filter")
    base = c.get("/api/v1/mentions?limit=1", headers=Hd).json()["total"]
    # 期望条数**从落库用的语料现读**（首屏只灌 dji），不写死某次快照
    assert base == len(SC.serve_entries("dji"))
    assert c.get("/api/v1/mentions?limit=1&demo=true", headers=Hd).json()["total"] == 0
    assert c.get("/api/v1/mentions?limit=1&demo=false", headers=Hd).json()["total"] == base
    n = _seed_fiction(Hd)
    assert c.get("/api/v1/mentions?limit=1&demo=true", headers=Hd).json()["total"] == n
    assert c.get("/api/v1/mentions?limit=1&demo=false", headers=Hd).json()["total"] == base
    assert c.get("/api/v1/mentions?limit=1", headers=Hd).json()["total"] == base + n
    Hr, _ = _login(c, "real", "prov_filter_r")
    # 期望条数**从随包语料现读**，不写死某次快照。
    # 真实契约是「真实组织里每一条都是真实采集，且条数等于随包语料总量」，
    # 语料从 864 重建到 2679 时这条契约不变 —— 写死 864 会把一次正常升级判成回归。
    want = RC.doc().get("total")
    assert c.get("/api/v1/mentions?limit=1&demo=false", headers=Hr).json()["total"] == want
    assert c.get("/api/v1/mentions?limit=1&demo=true", headers=Hr).json()["total"] == 0


def test_whitelist_projections_keep_is_demo():
    """两道后端白名单：漏一个键，域层补的标注就到不了前端（V13 质量信号踩过同一个坑）。"""
    ev = {"mention_id": 1, "content": "x" * 500, "is_demo": True, "url": None}
    assert R._brief_ev(ev, 100)["is_demo"] is True
    op = {"author": "a", "content": "y" * 500, "is_demo": False}
    assert R._lean_opinion(op, 100)["is_demo"] is False
    assert "is_demo" in R._EV_KEEP and "is_demo" in R._HOT_OP_KEEP


def test_evidence_serializers_carry_demo_and_url():
    """_ev5/_ev4 原来不返回 url，导致前端按「无 url」把真实行误标成演示。"""
    class M:
        id = 5
        author = "a"
        upvotes = 3
        content = "正文"
        sentiment = "negative"
        risk_level = "high"
        url = "https://www.zhihu.com/question/1/answer/2"
        external_id = "206799063688"
        event_key = "evt_q1"
        comments = []
        author_meta = {}
        question = {}
        collections = 0
        comment_count = 0

    m = M()
    for fn in (I._ev5, I._ev4, I._quote_full, I._ev_top):
        out = fn(m)
        assert out["is_demo"] is False, fn.__name__
        assert out["url"] == m.url, fn.__name__
    assert I.post_meta(m)["is_demo"] is False


def test_source_mix_counts():
    rows = [_Row("corpus-a-1"), _Row("demo-1-1"), _Row("123")]
    mix = I.source_mix(rows)
    assert (mix["demo_count"], mix["real_count"], mix["total"]) == (2, 1, 3)
    assert mix["notice"]
    assert I.source_mix([_Row("123")])["notice"] == ""


def test_aggregates_expose_source_composition(c):
    """四个聚合端点必须如实报来源构成：全真实 → demo_count=0 + 零虚构声明；
    掺入虚构行后必须立刻计入 demo_count 并挂虚构声明（对照由 services.seed_demo 现造）。
    只断言「有这两个键」不够 —— 键在而数字恒 0 同样是假声明。"""
    Hd, _ = _login(c, "demo", "prov_agg")
    paths = ("/intelligence/events", "/intelligence/battlecard", "/intelligence/voc", "/intelligence/kols")
    want = len(SC.serve_entries("dji"))      # 首屏空间条数现读，不写死快照
    for path in paths:
        j = c.get("/api/v1" + path, headers=Hd).json()
        assert "demo_count" in j and "real_count" in j, path
        assert j["demo_count"] == 0 and j["real_count"] == want, path
        assert j["notice"] == "", path
    n = _seed_fiction(Hd)
    for path in paths:
        j = c.get("/api/v1" + path, headers=Hd).json()
        assert j["demo_count"] == n and j["real_count"] == want, path
        assert j["notice"] == SC.DEMO_NOTICE, path


def test_hot_opinions_stamped_from_topic(c):
    """观点是 JSON，没有 external_id；唯一可靠判据是话题本身的 is_demo。"""
    Hd, _ = _login(c, "demo", "prov_hot")
    j = c.get("/api/v1/hot-topics?limit=5", headers=Hd).json()
    topics = j["items"] if isinstance(j, dict) else j
    checked = 0
    for t in topics:
        for o in t.get("opinions") or []:
            assert o.get("is_demo") == t["is_demo"]
            checked += 1
    assert checked > 0
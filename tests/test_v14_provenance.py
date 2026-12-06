"""V14 溯源链路闸门：虚构行在**每一条**展示链路上都必须可区分，且绝不反向误标真实行。

判据唯一来源 quality.is_demo_row（external_id 前缀），零迁移。
这些用例覆盖后端 6 个序列化点 + 3 道白名单投影，任何一处漏键都会红。
"""
import pytest

from backend.saas import quality as Q
from backend.saas import intelligence as I
from backend.saas import routers as R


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


def test_mention_payload_carries_is_demo_both_ways(c):
    Hd, _ = _login(c, "demo", "prov_demo")
    Hr, _ = _login(c, "real", "prov_real")
    d = c.get("/api/v1/mentions?limit=3", headers=Hd).json()
    r = c.get("/api/v1/mentions?limit=3", headers=Hr).json()
    assert d["items"] and all(m["is_demo"] is True for m in d["items"])
    assert r["items"] and all(m["is_demo"] is False for m in r["items"])
    # 详情端点走同一个序列化器
    one = c.get(f"/api/v1/mentions/{r['items'][0]['id']}", headers=Hr).json()
    assert one["is_demo"] is False


def test_notice_is_org_scoped_not_global(c):
    """实测每个组织要么全演示要么全真实：真实语料组织绝不能被挂上演示声明。"""
    Hd, _ = _login(c, "demo", "prov_notice_d")
    Hr, _ = _login(c, "real", "prov_notice_r")
    d = c.get("/api/v1/mentions?limit=1", headers=Hd).json()
    r = c.get("/api/v1/mentions?limit=1", headers=Hr).json()
    assert d["notice"] and d["demo_total"] > 0
    assert r["notice"] == "" and r["demo_total"] == 0
    assert d["page_demo"] == 1 and r["page_demo"] == 0


def test_source_filter_three_states(c):
    Hd, _ = _login(c, "demo", "prov_filter")
    base = c.get("/api/v1/mentions?limit=1", headers=Hd).json()["total"]
    only_demo = c.get("/api/v1/mentions?limit=1&demo=true", headers=Hd).json()["total"]
    only_real = c.get("/api/v1/mentions?limit=1&demo=false", headers=Hd).json()["total"]
    assert only_demo == base and only_real == 0
    Hr, _ = _login(c, "real", "prov_filter_r")
    # 期望条数**从随包语料现读**，不写死某次快照。
    # 真实契约是「真实组织里每一条都是真实采集，且条数等于随包语料总量」，
    # 语料从 864 重建到 2679 时这条契约不变 —— 写死 864 会把一次正常升级判成回归。
    from backend.saas import real_corpus as RC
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
    Hd, _ = _login(c, "demo", "prov_agg")
    for path in ("/intelligence/events", "/intelligence/battlecard", "/intelligence/voc", "/intelligence/kols"):
        j = c.get("/api/v1" + path, headers=Hd).json()
        assert "demo_count" in j and "real_count" in j, path
        assert j["demo_count"] > 0, path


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
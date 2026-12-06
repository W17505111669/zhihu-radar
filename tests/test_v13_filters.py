"""第3期：把质量信号变成用户「可选」—— /mentions 筛选与排序的回归测试。

机构号是**可选标签不是默认过滤**：品牌官方号的正式回应本身就是高价值舆情信号
（实测硬删机构号会丢掉 20.6% 的总赞同）。
"""
from backend.saas import quality
from backend.saas.database import SessionLocal
from backend.saas.models import Mention, Monitor


def _reg(c, email, org="测试品牌"):
    r = c.post("/api/v1/auth/register", json={"email": email, "password": "secret123",
                                             "name": "用户", "org_name": org})
    assert r.status_code == 200, r.text
    j = r.json()
    return {"Authorization": f"Bearer {j['token']}", "X-Org-Id": str(j["org_id"])}, j["org_id"]


def _org_with(c, email, rows):
    H, oid = _reg(c, email)
    db = SessionLocal()
    try:
        mon = Monitor(org_id=oid, name="m", brand="大疆", keywords=[], competitors=[])
        db.add(mon); db.commit()
        for r in rows:
            db.add(Mention(org_id=oid, monitor_id=mon.id, analyzed=True,
                           title=r.get("external_id", ""), **r))
        db.commit()
    finally:
        db.close()
    return H


def test_mentions_quality_only_preset(c):
    H = _org_with(c, "qonly@x.com", [
        dict(external_id="a", content="长" * 900, upvotes=120, comment_count=5,
             content_type="Article", quality_pass=True),
        dict(external_id="b", content="长" * 800, upvotes=0, comment_count=0,
             content_type="Article", quality_pass=False),
        dict(external_id="c", content="短", upvotes=3, comment_count=0,
             content_type="Answer", quality_pass=False),
        dict(external_id="d", content="官" * 700, upvotes=8, comment_count=2,
             content_type="Article", quality_pass=True, is_org_account=True),
        dict(external_id="e", content="摘" * 180, upvotes=None, comment_count=0,
             content_type="Answer", quality_pass=False, is_summary=True),
    ])
    assert c.get("/api/v1/mentions?limit=100", headers=H).json()["total"] == 5
    q = c.get("/api/v1/mentions?quality_only=true&limit=100", headers=H).json()
    assert q["total"] == 2
    assert {m["title"] for m in q["items"]} == {"a", "d"}
    assert all(m["quality_pass"] for m in q["items"])
    # 类型 / 有评论 两个维度可独立叠加
    art = c.get("/api/v1/mentions?content_type=Article&limit=100", headers=H).json()
    assert art["total"] == 3
    hc = c.get("/api/v1/mentions?has_comments=true&limit=100", headers=H).json()
    assert hc["total"] == 2


def test_mentions_min_upvotes_excludes_unknown(c):
    """赞同未知（NULL）不得冒充达标：连 min_upvotes=0 都要把它排除。"""
    H = _org_with(c, "minup@x.com", [
        dict(external_id="k", content="x", upvotes=None),
        dict(external_id="z", content="x", upvotes=0),
    ])
    j = c.get("/api/v1/mentions?min_upvotes=0&limit=100", headers=H).json()
    assert j["total"] == 1, "NULL 赞同不该满足 >= 0"
    assert c.get("/api/v1/mentions?limit=100", headers=H).json()["total"] == 2


def test_mentions_org_account_is_optional_tag(c):
    H = _org_with(c, "orgtag@x.com", [
        dict(external_id="o", content="官方回应", upvotes=1, is_org_account=True,
             author_badge_text="已认证机构号"),
        dict(external_id="p", content="个人长测", upvotes=9, is_org_account=False),
    ])
    # 默认不过滤：机构官方回应本身是高价值信号
    assert c.get("/api/v1/mentions?limit=100", headers=H).json()["total"] == 2
    only = c.get("/api/v1/mentions?org_account=true&limit=100", headers=H).json()
    assert only["total"] == 1 and only["items"][0]["is_org_account"] is True
    assert only["items"][0]["author_badge_text"] == "已认证机构号"
    excl = c.get("/api/v1/mentions?org_account=false&limit=100", headers=H).json()
    assert excl["total"] == 1 and excl["items"][0]["is_org_account"] is False


def test_mentions_sort_whitelist_and_nulls_last(c):
    H = _org_with(c, "sortwl@x.com", [
        dict(external_id="n", content="x" * 10, upvotes=None),
        dict(external_id="lo", content="x" * 900, upvotes=1),
        dict(external_id="hi", content="x" * 20, upvotes=99),
    ])
    by_up = c.get("/api/v1/mentions?sort=upvotes&limit=100", headers=H).json()["items"]
    assert [m["upvotes"] for m in by_up] == [99, 1, None], "赞同未知必须排最后"
    by_len = c.get("/api/v1/mentions?sort=chars&limit=100", headers=H).json()["items"]
    lens = [m["content_chars"] for m in by_len]
    assert lens == sorted(lens, reverse=True)
    # 白名单之外的排序值不得注入 SQL，回落默认口径
    bad = c.get("/api/v1/mentions?sort=upvotes;DROP TABLE mentions--&limit=100", headers=H)
    assert bad.status_code == 200
    assert [m["upvotes"] for m in bad.json()["items"]] == [99, 1, None]


def test_mention_projection_exposes_quality_signals(c):
    """质量信号必须出现在 API 投影里，否则前端筛选控件是死的。"""
    H = _org_with(c, "proj@x.com", [
        dict(external_id="s", content="摘" * 180, upvotes=None, is_summary=True,
             content_type="Answer", authority_level="4", author_badge_text="已认证机构号",
             ranking_score=2.31, is_org_account=True, quality_pass=False),
    ])
    m = c.get("/api/v1/mentions?limit=100", headers=H).json()["items"][0]
    assert m["upvotes"] is None                     # 缺失保持 null，绝不投影成 0
    assert m["is_summary"] is True and m["is_org_account"] is True
    assert m["content_type"] == "Answer" and m["authority_level"] == "4"
    assert m["author_badge_text"] == "已认证机构号" and m["ranking_score"] == 2.31
    assert m["quality_pass"] is False


def test_votes_text_never_renders_missing_as_zero():
    assert quality.votes_text(None) == "未返回"
    assert quality.votes_text(0) == "0"
    assert quality.votes_text(503) == "503"
    assert quality.votes_text("bad") == "未返回"
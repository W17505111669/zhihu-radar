"""V13 真实数据质量改造的回归测试（串行跑，不与 test_saas 并行）。

覆盖：缺失≠0 的投影口径、检索面不丢竞品、深采默认停用稀缺接口补量、
质量门槛 + 过滤计数留证、质量信号真的落库、LLM prompt 不泄漏 None、发布时间口径。
"""
import datetime as dt

from sqlalchemy import select

from backend.llm import LLMConfig
from backend.saas import quality, services
from backend.saas.database import SessionLocal
from backend.saas.models import HotTopic, Mention, Monitor, Organization
from backend.saas.seed_corpus import SPACES


def _reg(c, email, org="测试品牌"):
    r = c.post("/api/v1/auth/register", json={"email": email, "password": "secret123",
                                             "name": "用户", "org_name": org})
    assert r.status_code == 200, r.text
    j = r.json()
    return {"Authorization": f"Bearer {j['token']}", "X-Org-Id": str(j["org_id"])}, j["org_id"]


def _ok_analysis(sentiment="positive", risk="low"):
    # V20 起真实性判定改口径：模型必须给 ad_ratio + 原文证据，档位由 authenticity.decide() 定。
    # 桩数据不带 ad_ratio 会被 AUTH.parse 判为无效并抛 LLMError（**这是正确行为**，
    # 绝不回落 real_user 冒充已判定），所以桩必须按新契约给全字段。
    # 0.0 + 空证据 = 「一条推广都没有」，是合法组合。
    return {"sentiment": sentiment, "sentiment_score": 0.4, "risk_level": risk,
            "risk_reason": "", "topics": [], "is_competitor": False,
            "matched_brand": "大疆", "authenticity": "real_user",
            "ad_ratio": 0.0, "ad_evidence": [], "has_ad_component": False,
            "authenticity_reason": "真实体验，无推广内容"}


def test_real_hot_topic_projects_missing_metrics_as_none(c):
    """官方 hot_list 只给 Title/Url/ThumbnailUrl/Summary —— 没有热度、没有观点。

    落库的 heat=0 / polarization=0.0 是「接口没给」，不是「热度为零 / 达成共识」。
    修复前前端 polBadge(0.0) 落到最后一档，每条真实热榜都显示一枚**绿色正向**
    「共识为主 0%」徽标 —— 用缺失数据断言结论。
    """
    H, oid = _reg(c, "hotmissing@x.com")
    db = SessionLocal()
    try:
        db.add(HotTopic(org_id=oid, title="[真实] 某话题上热榜", category="知乎热榜",
                        heat=0, polarization=0.0, summary="接口摘要", url=None,
                        related_brands=[], opinions=[], is_demo=False))
        db.add(HotTopic(org_id=oid, title="[演示] 有观点的话题", category="财经商业",
                        heat=12345, polarization=0.62, summary="演示", url=None,
                        related_brands=[], opinions=[{"content": "观点正文", "upvotes": 10}], is_demo=True))
        db.commit()
    finally:
        db.close()
    items = c.get("/api/v1/hot-topics?limit=100", headers=H).json()["items"]
    real = next(t for t in items if not t["is_demo"])
    demo = next(t for t in items if t["is_demo"])
    assert real["heat"] is None, "热度未提供必须投影 None，不能是 0"
    assert real["polarization"] is None, "无观点就没有极化度，不能是 0.0"
    assert real["opinion_count"] == 0
    # 演示行有真实数值，必须原样保留（缺失降级不得误伤有数据的行）
    assert demo["heat"] == 12345 and demo["polarization"] == 0.62


def test_harvest_queries_cover_every_competitor():
    """检索面重排后，浅采 cap=6 / 深采 cap=16 都不得整侧漏竞品。

    修复前顺序是 品牌 → keywords → 通用痛点(10) → 竞品，再 [:16]/[:6]，
    8 个预置产业空间全部只监控到第 1 个竞品。
    """
    for s in SPACES:
        if not s.get("competitors"):
            continue
        mon = Monitor(org_id=0, name="t", brand=s["brand"],
                      keywords=s.get("keywords") or [], competitors=s["competitors"])
        qs = services.harvest_queries(mon)
        for cap in (6, 16):
            keep, _ = quality.take_dims(qs, cap)
            for comp in s["competitors"]:
                assert any(comp in q for q in keep), f"{s['short']} cap={cap} 漏竞品 {comp}"


def test_deep_harvest_skips_question_probe_by_default(monkeypatch):
    """问题发现额度 100/天且与问题推荐共用；question_answers 只给 ~200 字摘要、无赞同无作者。

    深采主路默认**不得**再调它补量 —— 把最稀缺的额度换几乎不可用的内容，
    正是「额度不够」这种感觉的真正来源。
    """
    called = {"answers": 0, "search": 0}

    def fake_search(q, count=10):
        called["search"] += 1
        return [{"ContentID": f"{q}-{i}", "ContentText": "实测长文正文" * 120,
                 "VoteUpCount": 5, "CommentCount": 2, "ContentType": "Article",
                 "Url": f"https://www.zhihu.com/question/99{i}/answer/{i}",
                 "AuthorName": "真实答主", "CreateTime": 1764000000}
                for i in range(3)]

    def boom_answers(*a, **k):
        called["answers"] += 1
        raise AssertionError("深采主路默认不应调用 question_answers_all")

    monkeypatch.setattr(services.zhihu_api, "configured", lambda: True)
    monkeypatch.setattr(services.zhihu_api, "zhihu_search", fake_search)
    monkeypatch.setattr(services.zhihu_api, "question_answers_all", boom_answers)
    monkeypatch.setattr(services, "analyze_mention", lambda *a, **k: _ok_analysis("negative"))
    db = SessionLocal()
    try:
        o = Organization(name="深采不探问题", slug="no-probe-org", plan="enterprise")
        db.add(o); db.commit()
        mon = Monitor(org_id=o.id, name="m", brand="大疆", keywords=[], competitors=["影石"])
        db.add(mon); db.commit()
        r = services.deep_harvest_monitor(db, mon, LLMConfig(api_key=""), max_items=50)
        assert r["ok"] is True, r
        assert called["answers"] == 0, "默认仍在用稀缺的问题发现额度补量"
        assert r["question_probe"] is False
        assert called["search"] > 0 and r["new"] > 0
        assert r["quality_gate"]["min_chars"] == 500
    finally:
        db.close()


def test_deep_harvest_filters_low_quality_with_evidence(monkeypatch):
    """零质量门槛是原实现的确诊缺陷：29 字碎帖和 1186 字长测同等入库。

    现在不达标的**不入库但计数留证**，用户能看到本次砍了多少、为什么砍。
    """
    def fake_search(q, count=10):
        return [
            {"ContentID": "good", "ContentText": "深度长测" * 200, "VoteUpCount": 12,
             "CommentCount": 3, "ContentType": "Article", "AuthorName": "测评UP",
             "AuthorityLevel": "3", "AuthorBadgeText": "相机话题下的优秀答主",
             "RankingScore": 1.42, "Url": "https://zhuanlan.zhihu.com/p/1", "CreateTime": 1700000000},
            {"ContentID": "short", "ContentText": "太垃圾了", "VoteUpCount": 0,
             "CommentCount": 0, "ContentType": "Answer", "Url": "https://www.zhihu.com/answer/2"},
            {"ContentID": "silent", "ContentText": "无人问津的长文" * 100, "VoteUpCount": 0,
             "CommentCount": 0, "ContentType": "Article", "Url": "https://zhuanlan.zhihu.com/p/3"},
        ]

    monkeypatch.setattr(services.zhihu_api, "configured", lambda: True)
    monkeypatch.setattr(services.zhihu_api, "zhihu_search", fake_search)
    monkeypatch.setattr(services, "analyze_mention", lambda *a, **k: _ok_analysis())
    db = SessionLocal()
    try:
        o = Organization(name="质量门槛", slug="gate-org", plan="enterprise")
        db.add(o); db.commit()
        mon = Monitor(org_id=o.id, name="m", brand="大疆", keywords=[], competitors=[])
        db.add(mon); db.commit()
        r = services.deep_harvest_monitor(db, mon, LLMConfig(api_key=""), max_items=50)
        assert r["new"] == 1, f"只应入库 1 条合格长文，实际 {r['new']}"
        assert r["filtered_low_quality"] >= 2
        assert set(r["filtered_reasons"]) >= {"短于500字且无互动", "无赞同且无评论"}
        m = db.execute(select(Mention).where(Mention.org_id == o.id)).scalars().first()
        # 质量信号必须真的落库，否则前端无法按质量筛选
        assert m.content_type == "Article" and m.authority_level == "3"
        assert m.author_badge_text == "相机话题下的优秀答主"
        assert m.ranking_score == 1.42 and m.comment_count == 3
        assert m.is_org_account is False and m.is_summary is False
        assert m.quality_pass is True and m.content_chars == len(m.content)
        assert m.upvotes == 12
        assert m.published_at is not None
    finally:
        db.close()


def test_shallow_run_also_applies_gate(monkeypatch):
    """浅采与深采必须用同一把尺，否则「入库认定的高质量」和「前端筛的高质量」会打架。"""
    def fake_search(q, count=10):
        return [{"ContentID": f"{q}-ok", "ContentText": "长文" * 400, "VoteUpCount": 2,
                 "CommentCount": 0, "ContentType": "Article", "Url": "https://zhuanlan.zhihu.com/p/9"},
                {"ContentID": f"{q}-bad", "ContentText": "短", "VoteUpCount": 0,
                 "CommentCount": 0, "ContentType": "Answer", "Url": "https://www.zhihu.com/answer/9"}]

    monkeypatch.setattr(services.zhihu_api, "configured", lambda: True)
    monkeypatch.setattr(services.zhihu_api, "zhihu_search", fake_search)
    monkeypatch.setattr(services, "analyze_mention", lambda *a, **k: _ok_analysis())
    db = SessionLocal()
    try:
        o = Organization(name="浅采门槛", slug="shallow-gate-org", plan="enterprise")
        db.add(o); db.commit()
        mon = Monitor(org_id=o.id, name="m", brand="大疆", keywords=[], competitors=["影石"])
        db.add(mon); db.commit()
        r = services.run_monitor(db, mon, LLMConfig(api_key=""))
        assert r["ok"] is True
        assert r["filtered_low_quality"] >= 1
        assert r["dims_dropped"], "浅采 cap=6 之外的维度必须报出来留证"
        rows = db.execute(select(Mention).where(Mention.org_id == o.id)).scalars().all()
        assert rows and all(len(m.content) >= 500 for m in rows)
        assert all(m.quality_pass for m in rows)
    finally:
        db.close()


def test_analyze_prompt_never_leaks_none(monkeypatch):
    """赞同缺失时不得把字面「None」喂给模型：「高传播」是风险分级判据之一。"""
    seen = {}

    def fake_chat(sys, user, cfg):
        seen["user"] = user
        return _ok_analysis("neutral")

    monkeypatch.setattr(services, "chat_json", fake_chat)
    services.analyze_mention("正文", "大疆", [], None, LLMConfig(api_key="x"))
    assert "赞同数：None" not in seen["user"]
    assert "未返回" in seen["user"]
    services.analyze_mention("正文", "大疆", [], 0, LLMConfig(api_key="x"))
    assert "赞同数：0" in seen["user"]      # 真实 0 必须如实给 0，不能也写成未返回


def test_published_at_prefers_create_time():
    """EditTime 官方语义是「发布或更新」，二义；CreateTime 才是发布时间。"""
    got = services._edit_time({"CreateTime": 1700000000, "EditTime": 1764000000})
    assert got == dt.datetime.fromtimestamp(1700000000, dt.timezone.utc)
    assert services._edit_time({"EditTime": 1764000000}) is not None
    assert services._edit_time({}) is None
    assert services._edit_time({"CreateTime": "bad"}) is None


def test_missing_votes_counts_none_not_zero():
    """加权占比对外呈现时必须能披露缺失条数：None 与真实 0 语义不同。"""
    class M:
        def __init__(self, u):
            self.upvotes = u

    assert services.missing_votes([M(None), M(0), M(5), M(None)]) == 2
    assert services.missing_votes([]) == 0
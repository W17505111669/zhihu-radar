"""质量口径与检索面的回归测试（纯函数，不碰数据库、不打任何真实接口）。

这些断言的数字全部来自 2026-12-05 的真实实测留证，不是拍脑袋：
105 条真实 zhihu_search 内容 / 总赞同 2575，⭐ 门槛留 61 条、保住 95.1% 信号。
见 docs/真实数据质量策略.md §四 与 §十一（主代理独立复算）。
"""
import pytest

from backend.saas import quality as Q
from backend.saas.seed_corpus import SPACES


def _item(chars=600, up=3, cc=0, body=None, **kw):
    d = {"ContentText": body if body is not None else "测" * chars,
         "VoteUpCount": up, "CommentCount": cc, "ContentType": "Article"}
    d.update(kw)
    return d


# ---------------- 缺失语义：None 与真实 0 必须可区分 ----------------
def test_int_or_none_never_fabricates_zero():
    assert Q.int_or_none(None) is None
    assert Q.int_or_none("") is None
    assert Q.int_or_none("abc") is None
    assert Q.int_or_none(True) is None          # bool 不是赞同数
    assert Q.int_or_none(0) == 0                # 真实 0 是合法值，必须留住
    assert Q.int_or_none("12") == 12
    assert Q.int_or_none(-5) == -5


def test_summary_only_item_is_marked_not_zero_upvoted():
    """question_answers 真实契约：只有 ContentToken/ContentType/Summary/Url。"""
    it = {"ContentToken": "t1", "ContentType": "Answer", "Summary": "摘" * 180,
          "Url": "https://www.zhihu.com/question/1/answer/2"}
    assert Q.is_summary(it) is True
    assert Q.int_or_none(it.get("VoteUpCount")) is None
    q = Q.quality(it)
    assert q["upvotes"] is None and q["pass"] is False
    assert q["reason"] == "短于500字且无互动"
    assert Q.quality_fields(it)["is_summary"] is True


# ---------------- ⭐ 门槛 ----------------
def test_gate_matches_measured_star_rule():
    assert Q.quality(_item(600, up=1))["pass"] is True          # 长文 + 有赞
    assert Q.quality(_item(600, up=0, cc=1))["pass"] is True     # 长文 + 有评论（OR 分支）
    assert Q.quality(_item(600, up=0, cc=0))["pass"] is False    # 长文但零互动
    assert Q.quality(_item(499, up=99))["pass"] is False         # 差一字也不放行
    assert Q.quality(_item(500, up=1))["pass"] is True           # 边界含等号
    assert Q.quality(_item(300, up=0, cc=0))["pass"] is False


def test_gate_reason_is_countable():
    """过滤原因必须是可聚合的短语，否则「本次过滤 N 条」无法归因留证。"""
    reasons = {Q.quality(_item(200, 0, 0))["reason"],
               Q.quality(_item(200, 5, 0))["reason"],
               Q.quality(_item(900, 0, 0))["reason"]}
    assert reasons == {"短于500字且无互动", "短于500字", "无赞同且无评论"}


def test_acute_safety_valve_keeps_fresh_crisis():
    """刚发出、还没人赞的事故帖不能漏 —— 舆情产品漏「起火」比多收水贴严重得多。"""
    fresh = _item(260, up=0, cc=0, body="电池起火" + "描" * 250)
    q = Q.quality(fresh)
    assert q["pass"] is True and q["critical"] is True
    # 但 29 字碎帖仍然不收（无信息量、无法核实）
    assert Q.quality(_item(0, 0, 0, body="起火了"))["pass"] is False


def test_valve_does_not_swallow_the_gate():
    """安全阀只收急性安全/监管词，不收品类日常抱怨词。

    实测：把「炸机/维权/推诿/退款难」也放进安全阀会额外放行 18 条（105→79），
    因为「炸机」在大疆域是高频普通抱怨词，等于把门槛作废。
    """
    for w in ("炸机", "维权", "推诿", "退款难", "售后"):
        it = _item(300, up=0, cc=0, body=w + "描" * 297)
        assert Q.quality(it)["pass"] is False, f"{w} 不该触发安全阀"


def test_deep_layer_is_display_only():
    """>=1000 字只做展示分层：实测当入库门槛会丢掉 41.4% 的真实信号。"""
    q = Q.quality(_item(1200, up=5))
    assert q["deep"] is True and q["pass"] is True
    q2 = Q.quality(_item(700, up=5))
    assert q2["deep"] is False and q2["pass"] is True     # 非深度层照样入库


# ---------------- 机构号：只认 AuthorBadgeText ----------------
def test_org_account_uses_badge_not_authority_level():
    """AuthorityLevel 3/4 覆盖 100/105 条，拿它当机构号过滤器会把语料删空（实测只剩 4 条）。"""
    org = _item(600, 5, AuthorBadgeText="已认证机构号", AuthorityLevel="4")
    person = _item(600, 5, AuthorBadgeText="相机话题下的优秀答主", AuthorityLevel="4")
    assert Q.is_org_account(org) is True
    assert Q.is_org_account(person) is False        # 同样是 '4'，但不是机构号
    assert Q.is_org_account(_item(600, 5, AuthorityLevel="3")) is False


def test_org_account_is_tag_not_filter():
    """机构官方回应本身是高价值舆情信号，永远不做默认过滤。"""
    org = _item(600, up=0, cc=0, AuthorBadgeText="已认证机构号")
    assert Q.quality(org)["org"] is True
    assert Q.quality(org)["pass"] is False          # 因零互动被门槛拦下，与机构身份无关
    org2 = _item(600, up=1, AuthorBadgeText="已认证机构号")
    assert Q.quality(org2)["pass"] is True          # 有互动就入库，不因机构身份被删


def test_authority_level_kept_as_string():
    """官方枚举是字符串 '1'~'4'，按 int 比较会错。"""
    f = Q.quality_fields(_item(600, 1, AuthorityLevel="4"))
    assert f["authority_level"] == "4" and isinstance(f["authority_level"], str)
    assert Q.quality_fields(_item(600, 1))["authority_level"] is None


# ---------------- 质量信号落库字段 ----------------
def test_quality_fields_preserve_all_signals():
    it = _item(700, 12, cc=3, ContentType="Answer", AuthorityLevel="3",
               AuthorBadgeText="已认证机构号", RankingScore=1.87)
    f = Q.quality_fields(it)
    assert f["content_type"] == "Answer"
    assert f["ranking_score"] == 1.87
    assert f["comment_count"] == 3
    assert f["is_org_account"] is True
    assert f["quality_pass"] is True
    assert f["content_chars"] == 700
    assert f["is_summary"] is False


def test_comment_count_falls_back_to_list_length():
    it = {"ContentText": "测" * 600, "CommentInfoList": [{"Content": "a"}, {"Content": "b"}]}
    assert Q.comment_count(it) == 2
    assert Q.quality(it)["pass"] is True            # 无 CommentCount 也能靠真实评论过门槛
    # comment_count 列是 NOT NULL DEFAULT 0，缺失语义由 is_summary 承载
    assert Q.quality_fields(it)["comment_count"] == 2
    summary = {"ContentToken": "t", "ContentType": "Answer", "Summary": "摘" * 100}
    f = Q.quality_fields(summary)
    assert f["comment_count"] == 0 and f["is_summary"] is True


def test_ranking_score_not_used_as_quality():
    """RankingScore 是文本相关度：极高档 ≥2.0 实测 8 条里 6 条 0 赞。不得当质量分。"""
    hi_rank_no_signal = _item(600, up=0, cc=0, RankingScore=2.4)
    assert Q.quality(hi_rank_no_signal)["pass"] is False


# ---------------- 检索面：词数硬限 ----------------
def test_multiword_model_counts_as_one_term():
    """实测「大疆 Mini 4 Pro」合格率 66.7%、最大 388 赞 —— 不能按 4 个空格词砍掉。"""
    assert Q.term_count("大疆 Mini 4 Pro") == 2
    assert Q.cap_query("大疆 Mini 4 Pro") == "大疆 Mini 4 Pro"
    assert Q.term_count("影石 Insta360 X4") == 2


def test_long_query_is_capped_to_three_terms():
    """实测 5 词查询「大疆 Air 3 逆光 炸机 理赔」最大赞同只有 1：长查询不是更精准，是更空。"""
    q = "大疆 Air 3 逆光 炸机 理赔"
    assert Q.term_count(q) > 3
    capped = Q.cap_query(q)
    assert Q.term_count(capped) <= 3
    assert capped.startswith("大疆")            # 永不丢掉品牌
    assert Q.cap_query("") == "" and Q.cap_query("   ") == ""


# ---------------- 检索面：竞品结构性不被截断 ----------------
@pytest.mark.parametrize("space", [s for s in SPACES if s.get("competitors")])
def test_no_competitor_dropped_at_any_cap(space):
    """原实现把竞品排最后再 [:16]/[:6]，8 个产业空间全部只监控到第 1 个竞品。

    现在竞品组合排最前，**任何 cap 都不会整侧漏竞品**（这是结构性修复，不是调大 cap）。
    """
    qs = Q.build_queries(space["brand"], space.get("keywords"), space.get("competitors"))
    for cap in (1, 2, 3, 6, 16):
        keep, _drop = Q.take_dims(qs, cap)
        covered = {c for c in space["competitors"] if any(c in q for q in keep)}
        if cap >= len(space["competitors"]):
            assert covered == set(space["competitors"]), f"{space['short']} cap={cap} 漏 {set(space['competitors']) - covered}"


def test_competitor_combos_come_first():
    qs = Q.build_queries("大疆", ["大疆 炸机"], ["影石", "安克"])
    assert qs[0] == "大疆 影石" and qs[1] == "大疆 安克"
    assert qs[-1] == "大疆"                     # 裸品牌兜底排最后（实测 0 赞多）


def test_attribute_words_beat_generic_complaint_words():
    """实测「大疆 避障」80% vs「大疆 售后」44.4%：属性词必须排在场景痛点之前。"""
    qs = Q.build_queries("大疆", [], ["影石"])
    assert qs.index("大疆 避障") < qs.index("大疆 售后")
    assert qs.index("大疆 续航") < qs.index("大疆 固件")


def test_every_space_has_attribute_and_model_words():
    """产品属性词按产业空间配置，不用一张通用投诉词表打天下。"""
    for s in SPACES:
        b = s["brand"]
        if b == "全网热榜":
            continue
        assert Q.ATTR_WORDS.get(b), f"{b} 缺产品属性词"
        assert Q.MODEL_WORDS.get(b), f"{b} 缺具体型号词"


def test_queries_deduped_and_all_within_term_cap():
    for s in SPACES:
        qs = Q.build_queries(s["brand"], s.get("keywords"), s.get("competitors"))
        assert len(qs) == len(set(qs)), f"{s['short']} 查询词有重复"
        assert all(q and Q.term_count(q) <= 3 for q in qs), f"{s['short']} 有超词或空查询"


def test_unknown_brand_gets_no_invented_attributes():
    """未知品牌不编造品类属性词，只保留竞品组合 + 用户词 + 通用场景兜底。"""
    qs = Q.build_queries("某新品牌", ["某新品牌 续航"], ["竞品A"])
    assert qs[0] == "某新品牌 竞品A"
    assert "某新品牌 避障" not in qs           # 不会套用大疆的无人机属性词
    assert qs[-1] == "某新品牌"


def test_take_dims_reports_dropped():
    """原来是静默 [:cap]；现在必须把丢弃的维度报出来留证。"""
    keep, drop = Q.take_dims(["a", "b", "c", "d"], 2)
    assert keep == ["a", "b"] and drop == ["c", "d"]
    assert Q.take_dims(["a"], 0)[0] == ["a"]    # cap 下限 1，不会退化成空检索面


def test_brand_not_duplicated_in_user_keyword():
    qs = Q.build_queries("大疆", ["大疆 避障"], [])
    assert qs.count("大疆 避障") == 1
    assert "大疆 大疆 避障" not in qs
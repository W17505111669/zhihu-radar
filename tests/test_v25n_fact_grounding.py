# -*- coding: utf-8 -*-
"""V25n：蓝队事实核验的**接地闸门**。

【这一类缺陷长什么样】提示词里写着「依据事实卡的判定理由」，后端零校验直接回传，
前端把 verdict + basis 渲染成确定语气的「事实核验」卡。事实卡缺席（未配置 / 知识库
额度耗尽 / 无命中）时模型照样编，用户读到的是「已确认事实」。
与副驾驶角标强校验、参数徽章原文子串校验是同一治理路数。

【本文件刻意不做的事】不写成「函数存在 / 字段存在」的字符串检查——那种闸门
字段不渲染也照样绿。这里全部真调函数、真比对正负两组的**分离度**。
"""
from backend.saas import services as S

CARD = ("v2.3.0 强逆光+低空悬停场景视觉模块帧丢失为已知固件逻辑缺陷；"
        "标称 46min 为无风理想悬停值，实际受风速/负载影响。")


def test_longest_common_span_is_verbatim_and_maximal():
    a = "据事实卡，标称 46min 为无风理想悬停值，故属用户误用"
    span = S._longest_common_span(a, CARD)
    assert span in a and span in CARD, "返回的片段不是双方的逐字子串"
    assert span == "标称 46min 为无风理想悬停值，", f"没取到最长片段：{span!r}"
    # 反空转：无交集时必须返回空串，不能返回随便一段。
    # 注意选串：中文常用字几乎都能在卡里找到单字命中（「无」就在「无风」里），
    # 所以这里用真正不相交的字符串——单字命中正是 _GROUND_MIN 存在的理由。
    assert S._longest_common_span("QRSTUVWXYZ", CARD) == ""
    assert S._longest_common_span("完全无关的一句话", CARD) == "无", "单字命中确实存在，阈值不可去"
    assert S._longest_common_span("", CARD) == ""
    assert S._longest_common_span(a, "") == ""


def test_grounded_and_fabricated_separate_cleanly():
    """正负两组必须**完全分离**，而不是靠一个猜出来的相似度阈值。"""
    good = [
        {"issue": "逆光避障失效", "verdict": "产品缺陷",
         "basis": "v2.3.0 强逆光+低空悬停场景视觉模块帧丢失为已知固件逻辑缺陷"},
        {"issue": "续航虚标", "verdict": "用户误用",
         "basis": "标称 46min 为无风理想悬停值，实际受风速/负载影响"},
    ]
    bad = [
        # 帧审计坐实的原型：把事实卡里没有的推送时间/批次/回滚能力说成已确认事实
        {"issue": "推送时间", "verdict": "产品缺陷",
         "basis": "已确认 v2.3.1 将于 5 月 31 日 18:00 全量推送，受影响批次可回滚"},
        # 只共享「产品」「用户」这类短词，不足以构成依据
        {"issue": "赔偿", "verdict": "用户误用", "basis": "产品方已同意全额理赔并不再追究用户责任"},
    ]
    g = S._ground_fact_check(good, CARD)
    b = S._ground_fact_check(bad, CARD)
    assert all(x["grounded"] for x in g), [x["ground_note"] for x in g]
    assert not any(x["grounded"] for x in b), [x.get("ground_span") for x in b]
    # 分离度：正组最短命中的字数必须严格大于负组最长命中
    gmin = min(len(x["ground_span"]) for x in g)
    bmax = max(len(S._longest_common_span(x["basis"], CARD)) for x in bad)
    assert gmin > bmax, f"正负两组没有分离：正组最短 {gmin}，负组最长 {bmax}"
    assert gmin >= S._GROUND_MIN > bmax


def test_no_fact_card_means_nothing_is_grounded():
    """事实卡为空时**一条都不许**标成已核验——这正是原来编造得以冒充事实的入口。"""
    items = [{"issue": "x", "verdict": "产品缺陷", "basis": CARD}]  # 理由哪怕逐字等于卡也不行
    for empty in ("", "   ", None):
        out = S._ground_fact_check(items, empty)
        assert len(out) == 1, "条目被静默丢弃了——降级要标注，不是消失"
        assert out[0]["grounded"] is False
        assert "未注入事实卡" in out[0]["ground_note"]
        assert "ground_span" not in out[0]


def test_grounding_keeps_original_fields_and_skips_non_dict():
    src = {"issue": "续航虚标", "verdict": "用户误用", "action": "数据辟谣",
           "basis": "标称 46min 为无风理想悬停值，实际受风速/负载影响"}
    out = S._ground_fact_check([src, "脏数据", None], CARD)
    assert len(out) == 1, "非 dict 条目应跳过而不是崩"
    for k, v in src.items():
        assert out[0][k] == v, f"原字段被改写：{k}"
    assert src.get("grounded") is None, "就地改了入参（应返回副本）"


def test_commitments_must_appear_verbatim_in_rewrite():
    rewrite = "我们将于 5 月 31 日 18:00 推送 v2.3.1 修复，并对受影响批次免费换新。"
    blue = {"added_commitments": [
        "5 月 31 日 18:00 推送 v2.3.1 修复",      # 逐字在
        "对受影响批次免费换新",                    # 逐字在
        "72 小时内公布序列号自查入口",             # 不在 → 必须剔除
        "  ", None, 42,
    ]}
    kept, dropped = S._kept_commitments(blue, rewrite)
    assert kept == ["5 月 31 日 18:00 推送 v2.3.1 修复", "对受影响批次免费换新"]
    assert dropped == 1, f"脏值不该计入剔除数，实际 {dropped}"
    assert all(c in rewrite for c in kept)


def test_demo_goes_through_the_same_gate_and_is_actually_grounded():
    """演示不豁免。反空转：必须真有条目且真判为接地，否则闸门可能只是返回了空列表。"""
    r = S.pr_redteam_demo()
    fc = r["fact_check"]
    assert len(fc) >= 2, "演示事实核验条目为空，闸门形同虚设"
    assert all(f["grounded"] is True for f in fc), [f["ground_note"] for f in fc]
    assert all(len(f["ground_span"]) >= S._GROUND_MIN for f in fc)
    # 承诺与事实分开：终版里的推送日期不得出现在事实核验的接地片段里
    spans = " ".join(f["ground_span"] for f in fc)
    assert "5 月 31 日" not in spans and "免费换新" not in spans, "把新承诺当成了已核验事实"
    assert r["commitments_dropped"] == 0
    assert all(c in r["rewrite"] for c in r["added_commitments"])
    # 字段 parity：真实返回也必须有这两个键（下面按源码断言，避免真调 LLM）
    src = (S.__file__ and open(S.__file__, encoding="utf-8").read())
    assert '"commitments_dropped": dropped' in src
    assert '_ground_fact_check(blue.get("fact_check", []), fact_card)' in src
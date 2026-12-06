"""V13 证据闸门：把随包证据里的关键数字锁进 CI。

这些断言全部只读 `docs/证据/*.json`（2026-12-05 官方接口实采留证），
**零 API 调用、零额度、零密钥**。任何一条红了，说明产品口径或文档数字漂移了。
复算脚本：scripts/recheck_evidence.py
"""
import json
from pathlib import Path

import pytest

from backend.saas import quality as Q
from backend.saas import seed_corpus as S

EV = Path(__file__).resolve().parent.parent / "docs" / "证据"


def _load(name):
    p = EV / name
    if not p.exists():
        pytest.skip(f"证据文件缺失：{p.name}")
    return json.loads(p.read_text(encoding="utf-8"))


def _search(d):
    return [it for k, v in d.items() if not k.startswith("_") for it in v]


def _union():
    u = {}
    for d in (_load("知乎接口真实样本.json"), _load("知乎查询面饱和度实测.json")):
        for it in _search(d):
            u.setdefault(it.get("Url") or it.get("ContentID"), it)
    return list(u.values())


def _v(it):
    return Q.int_or_none(it.get("VoteUpCount")) or 0


def test_evidence_union_is_105():
    """文档里所有「105 条口径」的分母必须真的是 105（不含 question_answers 的 20 条摘要）。"""
    assert len(_union()) == 105


def test_question_answers_contract_is_four_fields():
    """深采停用 question_answers 的依据：只有 4 个字段、无赞同无作者、Summary 全部 <500 字。"""
    qa = _load("知乎接口真实样本.json").get("_question_answers") or {}
    items = qa.get("Items") or []
    assert len(items) == 20
    for it in items:
        assert set(it) == {"ContentToken", "ContentType", "Summary", "Url"}
        assert len(it["Summary"]) < Q.MIN_CHARS
    assert not any("VoteUpCount" in it or "AuthorName" in it for it in items)


def test_quality_gate_numbers_match_docs():
    """纯门槛 61/105（保 95.1% 赞同）；加急性事件安全阀 76/105（保 95.3%）。"""
    U = _union()
    tot = sum(_v(i) for i in U)
    plain = [i for i in U if len(i.get("ContentText") or "") >= Q.MIN_CHARS
             and ((Q.int_or_none(i.get("VoteUpCount")) is not None and _v(i) >= 1) or Q.comment_count(i) >= 1)]
    gated = [i for i in U if Q.quality(i, i.get("ContentText") or "")["pass"]]
    assert (len(plain), len(gated), len(U)) == (61, 76, 105)
    assert round(100 * sum(map(_v, plain)) / tot, 1) == 95.1
    assert round(100 * sum(map(_v, gated)) / tot, 1) == 95.3
    assert len(gated) > len(plain)          # 安全阀只放宽不收紧


def test_org_account_attribution():
    """机构号门槛自身边际代价 406 赞（门槛内 16.6% / 全量 15.8%）；20.6% 是两个门槛的合计损失。"""
    U = _union()
    tot = sum(map(_v, U))
    base = [i for i in U if len(i.get("ContentText") or "") >= Q.MIN_CHARS]
    keep = [i for i in base if not Q.is_org_account(i)]
    bv, kv = sum(map(_v, base)), sum(map(_v, keep))
    assert (len(base), bv) == (81, 2450)
    assert (len(keep), kv) == (66, 2044)
    assert bv - kv == 406
    assert round(100 * (bv - kv) / bv, 1) == 16.6      # 机构号自身
    assert round(100 * (bv - kv) / tot, 1) == 15.8
    assert round(100 * (tot - kv) / tot, 1) == 20.6    # 合计（早期文档误记为机构号代价）
    assert all(Q.is_org_account(i) == ("机构" in (i.get("AuthorBadgeText") or "")) for i in U)


def test_authority_level_cannot_identify_org_accounts():
    """3/4 覆盖 100/105；当机构号过滤器并硬删 + ≥500 字后只剩 4 条 / 5 赞。"""
    U = _union()
    hi = [i for i in U if str(i.get("AuthorityLevel")) in ("3", "4")]
    assert len(hi) == 100
    rest = [i for i in U if str(i.get("AuthorityLevel")) not in ("3", "4")
            and len(i.get("ContentText") or "") >= Q.MIN_CHARS]
    assert (len(rest), sum(map(_v, rest))) == (4, 5)
    assert sum(1 for i in U if Q.is_org_account(i)) == 16


def test_competitor_coverage_at_product_caps():
    """产品实际 cap=6/16 下 9 个空间一个竞品组合都不丢；cap<竞品数时必然丢（不掩盖）。"""
    short_lost = []
    for s in S.SPACES:
        comps = s.get("competitors") or []
        qs = Q.build_queries(s["brand"], s.get("keywords"), comps)
        assert max(Q.term_count(q) for q in qs) <= Q.MAX_TERMS
        for cap in (6, 16):
            keep, _ = Q.take_dims(qs, cap)
            assert {c for c in comps if any(c in q for q in keep)} == set(comps), (s["short"], cap)
        keep1, _ = Q.take_dims(qs, 1)
        if comps and {c for c in comps if any(c in q for q in keep1)} != set(comps):
            short_lost.append(s["short"])
    assert len(short_lost) == 8      # cap=1 如实会丢 8 个空间，文档已标注
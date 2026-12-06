"""V22 · 真实性判定新口径（比例 + 原文证据，档位由代码判）。

【为什么这些断言值得存在】
旧判据一行「明显恰饭软广/带货话术 → suspected_ad；有真实使用细节 → real_user」
让 qwen4-max 把 2959 条真实内容里的 1050 条（35%）判成软广。根因是标准，不是模型。
新口径把「估比例」交给模型、「定档位」交给代码，于是：
  - 阈值可调且不必重跑大模型；
  - 每条判定都带原文逐字证据，评委能自己复核；
  - 校验不通过一律走「待重试」，绝不回落 real_user 冒充已判定。
这三条只要有一条被后来的改动破掉，产品就又开始说假话，所以逐条钉死。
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


# ---------------- 阈值与定档 ----------------

def test_decide_thresholds():
    from backend.saas import authenticity as A
    assert A.decide(0.70, "real_user") == ("suspected_ad", True)
    assert A.decide(0.50, "real_user") == ("suspected_ad", True)      # 边界含等号
    # 用户原话：「真实用户里夹杂一点广告，这种算真实用户」——只打软标，绝不降级
    assert A.decide(0.20, "real_user") == ("real_user", True)
    assert A.decide(0.10, "real_user") == ("real_user", True)
    assert A.decide(0.05, "real_user") == ("real_user", False)
    # 模型说软广但比例不够 → 不采纳它的档位
    assert A.decide(0.20, "suspected_ad") == ("real_user", True)
    # 与推广无关的判据在低比例时保留
    assert A.decide(0.0, "sarcasm") == ("sarcasm", False)
    assert A.decide(0.0, "suspected_troll") == ("suspected_troll", False)


def test_parse_rejects_unusable_output():
    from backend.saas import authenticity as A
    for raw in ({"ad_ratio": "高"}, {}, {"ad_ratio": 1.4}, {"ad_ratio": -0.1}):
        assert A.parse(raw, "正文")["ok"] is False
    # rubric 硬规则：比例 > 0 必须给出原文证据，否则视为无效
    assert A.parse({"ad_ratio": 0.6, "ad_evidence": []}, "正文")["ok"] is False
    # 比例 0 且无证据是合法的（一条推广都没有）
    assert A.parse({"ad_ratio": 0.0, "ad_evidence": []}, "正文")["ok"] is True


def test_parse_flags_paraphrased_evidence():
    """证据必须是原文连续子串；模型改写原文要被标出来，而不是替它圆过去。"""
    from backend.saas import authenticity as A
    r = A.parse({"ad_ratio": 0.6, "ad_evidence": ["闭眼入", "原文里没有这句"]}, "这机器闭眼入，实测很好")
    assert r["ok"] is True
    assert r["evidence_mismatch"] == ["原文里没有这句"]


# ---------------- 实时分析路径必须共用同一口径 ----------------

def test_live_prompt_uses_shared_rubric():
    from backend.saas import authenticity as A
    from backend.saas.services import _ANALYZE_SYS
    assert A.RUBRIC in _ANALYZE_SYS, "实时路径必须内嵌同一份 rubric，否则与快照口径分叉"
    assert "ad_ratio" in _ANALYZE_SYS and "ad_evidence" in _ANALYZE_SYS
    # 旧那行松判据必须彻底消失
    assert "带货话术" not in _ANALYZE_SYS
    assert "有真实使用细节 → real_user" not in _ANALYZE_SYS


def test_analyze_mention_applies_code_threshold(monkeypatch):
    from backend.saas import services
    from backend.llm import LLMConfig
    cfg = LLMConfig(api_key="test-key-not-real")
    # 模型说 real_user 但比例 0.8 → 代码必须改判 suspected_ad
    # stub 必须给**全部**判定键：analyze_mention 现在对情感/风险/主题与真实性同等严格，
    # 缺键即抛（原来缺 sentiment_score 会被静默填 0，正是热榜 150 条事故的成因）。
    monkeypatch.setattr(services, "chat_json", lambda *a, **k: {
        "sentiment": "positive", "sentiment_score": 0.6, "risk_level": "low",
        "risk_reason": "", "topics": ["影像"],
        "authenticity": "real_user", "ad_ratio": 0.8,
        "ad_evidence": ["闭眼入"], "authenticity_reason": "通篇卖点"})
    r = services.analyze_mention("这机器闭眼入，全面超越同类", "大疆", [], 10, cfg)
    assert r["authenticity"] == "suspected_ad"
    assert r["ad_ratio"] == 0.8 and r["has_ad_component"] is True


def test_analyze_mention_raises_on_invalid_not_default(monkeypatch):
    """校验失败必须抛 LLMError 走待重试，**绝不回落 real_user**。"""
    from backend.saas import services
    from backend.llm import LLMConfig, LLMError
    cfg = LLMConfig(api_key="test-key-not-real")
    monkeypatch.setattr(services, "chat_json", lambda *a, **k: {
        "sentiment": "neutral", "authenticity": "real_user", "ad_ratio": 0.9, "ad_evidence": []})
    with pytest.raises(LLMError):
        services.analyze_mention("正文", "大疆", [], 1, cfg)


def test_no_default_authenticity_fallback_left():
    """落库点不得再写 a.get('authenticity', 'real_user') —— 那是填默认值冒充已判定。"""
    src = _code(ROOT / "backend/saas/services.py")
    assert 'a.get("authenticity", "real_user")' not in src
    assert 'a["authenticity"]' in src


# ---------------- 比例必须落库，否则整件事看不见 ----------------

def test_api_projection_exposes_ratio(c):
    """前端拿不到比例就渲染不出复核块 —— 投影必须带这四个键。"""
    r = c.post("/api/v1/auth/real-login?sandbox=b220000000002")
    assert r.status_code == 200
    d = r.json()
    H = {"Authorization": f"Bearer {d['token']}", "X-Org-Id": str(d["org_id"])}
    j = c.get("/api/v1/mentions?limit=3", headers=H).json()
    items = j.get("items") or []
    assert items, j
    for k in ("ad_ratio", "ad_evidence", "has_ad_component", "authenticity_reason"):
        assert k in items[0], f"/mentions 投影缺 {k}"


def test_shipped_snapshot_evidence_is_verbatim():
    """★ 随包快照里**每一句**判据都必须是该条正文的连续子串。

    真实翻车（2026-12-06 自查）：写回时只写 ok 项、且把上一轮尚未剔除的改写引用一起合并进来，
    结果库里出现 110 句「原文根本没有」的话 —— 那等于我们替模型编证据给评委看。
    这条用例零 API、零额度，直接扫快照，口径一漂就红。
    """
    import json
    p = ROOT / "backend/saas/real_corpus.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    bad = []
    for k, blk in doc["spaces"].items():
        for x in blk["entries"]:
            content = x.get("content") or ""
            for e in (x.get("ad_evidence") or []):
                if e and e not in content:
                    bad.append((k, x.get("external_id"), e[:30]))
    assert not bad, f"快照里有 {len(bad)} 句非原文逐字的判据，前几条：{bad[:3]}"


def test_shipped_snapshot_ratio_has_evidence():
    """比例 > 0 必须至少有一句可复核证据；否则该条应退回原标签并把比例置 NULL。"""
    import json
    doc = json.loads((ROOT / "backend/saas/real_corpus.json").read_text(encoding="utf-8"))
    bad = [x.get("external_id") for blk in doc["spaces"].values() for x in blk["entries"]
           if (x.get("ad_ratio") or 0) > 0 and not x.get("ad_evidence")]
    assert not bad, f"{len(bad)} 条比例>0 却无证据：{bad[:5]}"


def test_shipped_snapshot_unjudged_is_null_not_zero():
    """未按新口径判过的条目 ad_ratio 必须是 None，**绝不能是 0.0**。

    0.0 的语义是「一条推广都没有」，None 是「没按新口径判过」。
    写回失败项时若图省事填 0，就等于宣称这些条已经复核过且清白。
    """
    import json
    doc = json.loads((ROOT / "backend/saas/real_corpus.json").read_text(encoding="utf-8"))
    for blk in doc["spaces"].values():
        for x in blk["entries"]:
            if not x.get("ad_evidence") and not x.get("has_ad_component"):
                assert x.get("ad_ratio") in (None, 0.0)
            reason = (x.get("authenticity_reason") or "").strip()
            if x.get("ad_ratio") is None:
                assert not x.get("ad_evidence"), "退回原标签的条目不该还留着证据"
                assert not x.get("has_ad_component"), "退回原标签的条目不该还挂软标"
                # 「没按新口径判过」的条目不该带判定理由 —— 否则它其实判过，
                # 比例却是 None，说明写回时把结果丢了。
                assert not reason, "ad_ratio=None 却带判定理由：判过但比例被丢了"
            else:
                # **这才是本用例真正要守的语义**：0.0 合法的前提是「判过且确实清白」。
                # 只断言 ad_ratio in (None, 0.0) 区分不了「判过清白」与「没判过图省事填 0」，
                # 而后者正是 docstring 说要禁的事。判定理由是语料里唯一可核的「判过」凭据
                # （随包 2959 条无 analyzed 列）：实测 2047 条 0.0 全部带理由、16 条 None 全部不带。
                assert reason, "有推广占比却没有判定理由：这个 0.0 是填出来的，不是判出来的"
                assert bool(x.get("has_ad_component")) == (x["ad_ratio"] >= 0.1), \
                    "软标必须与 ≥10% 阈值双向一致"
                if x["ad_ratio"] >= 0.5:
                    assert x.get("has_ad_component"), "≥50% 必带软标"


def test_columns_and_migration_exist():
    from backend.saas.models import Mention
    for col in ("ad_ratio", "ad_evidence", "has_ad_component", "authenticity_reason"):
        assert hasattr(Mention, col), f"Mention 缺列 {col}"
    mig = (ROOT / "backend/saas/database.py").read_text(encoding="utf-8")
    assert "ad_ratio" in mig and "ad_evidence" in mig and "has_ad_component" in mig
    # 可空列不得给 DEFAULT 0：NULL = 「V20 之前判的」，0.0 = 「一条推广都没有」，语义不同
    assert 'ADD COLUMN ad_ratio FLOAT"' in mig or "ad_ratio\", \"FLOAT\"" in mig


def test_seed_real_carries_ratio_to_db(c):
    """快照里的 ad_ratio 必须真的进库 —— 否则重判结果到不了前端。"""
    from backend.saas import real_corpus
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention, Organization
    r = c.post("/api/v1/auth/real-login?sandbox=b220000000001")
    assert r.status_code == 200, r.text[:200]
    oid = r.json()["org_id"]
    db = SessionLocal()
    doc = real_corpus.doc()
    key = next(iter(doc["spaces"]))
    try:
        org = db.get(Organization, oid)
        # 造一条带比例与证据的快照条目，走真实 seed_real 路径
        probe = {"external_id": "9990001112223334445", "title": "口径探针", "content": "闭眼入，全面超越同类" * 40,
                 "author": "探针作者", "upvotes": 3, "url": "https://www.zhihu.com/question/1",
                 "sentiment": "positive", "authenticity": "suspected_ad",
                 "ad_ratio": 0.85, "ad_evidence": ["闭眼入"], "has_ad_component": True,
                 "authenticity_reason": "通篇卖点无实测"}
        doc["spaces"][key]["entries"].append(probe)
        real_corpus.seed_real(db, org)
        db.commit()
        m = db.query(Mention).filter(Mention.org_id == oid,
                                     Mention.external_id == "9990001112223334445").one()
        assert m.ad_ratio == 0.85
        assert m.ad_evidence == ["闭眼入"]
        assert m.has_ad_component is True
        assert m.authenticity == "suspected_ad"
        assert m.authenticity_reason == "通篇卖点无实测"
    finally:
        # doc() 是进程级缓存，探针必须摘掉，否则 real_corpus.total() 等断言会被污染。
        doc["spaces"][key]["entries"] = [
            e for e in doc["spaces"][key]["entries"]
            if str(e.get("external_id")) != "9990001112223334445"]
        db.close()
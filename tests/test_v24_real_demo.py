"""V24 · 演示入口换真实语料的回归闸门（2026-12-06）。

换源不是「把 seed_corpus.json 换成 real_corpus.json」，而是 **source-aware 落库路径**：
虚构档案与它的质检闸门完全不动，只有 seed_space / seed_hot_topics 改走 serve_* 系列。
本文件钉死这次换源的每一条不变量 —— 每条都对应一个**如果漏掉就会当场对评委说假话**的缺陷：

  ① 真实行落 corpus- 前缀 → 2959 条真实内容被盖「原创虚构」灰标（旧审计第 1/8 条）。
  ② 真实行 url 落空 → 「查看知乎原文」整块消失（旧审计第 3 条）。
  ③ published_at 用 now- 偏移合成 → 十年真实分布被压成 24 小时（旧审计第 44/64 条）。
  ④ 登录页/notice 仍写「原创虚构」→ 对评委的假承诺。
  ⑤ 真实 hot_list 不返回热度/极化度却写 0 → 「热度 0 / 完全共识」用缺失数据断言结论。
  ⑥ question_answers 不返回作者/赞同/评论数却补 0 或编「@知乎用户」→ 凭空造署名与互动。
  ⑦ event_key 全空却把「全部负面」说成单一事件集中发酵。
  ⑧ 模板草稿简报在 demo=False 后失去来源标注 → 模板文案冒充 AI 结论。
  ⑨ 虚构兜底分支被换源改坏 → 没带真实语料的部署打开是空白产品。

源码断言一律先剥 docstring 与注释，否则用例会被自己的说明文字喂饱（本项目已踩过两次）。
"""
from __future__ import annotations

import ast
import datetime as dt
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


def _demo(c, tag):
    r = c.post(f"/api/v1/auth/demo-login?sandbox={tag}")
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    return {"Authorization": f"Bearer {d['token']}", "X-Org-Id": str(d["org_id"])}, d


# ---------------- ①②③ 真实行的前缀 / 链接 / 时间 ----------------

def test_demo_rows_are_real_not_corpus_prefixed(c):
    """演示组织落库的行必须全部是真实行：零 is_demo、条条真实知乎链接。"""
    H, d = _demo(c, "b240000000001")
    m = c.get("/api/v1/mentions?limit=100", headers=H).json()
    assert m["total"] > 0 and m["demo_total"] == 0, "演示入口仍在灌虚构行"
    assert m["items"]
    for x in m["items"]:
        assert x["is_demo"] is False, f"真实内容被判成演示：{x['title'][:30]}"
        assert str(x.get("url") or "").startswith(("https://www.zhihu.com/", "https://zhuanlan.zhihu.com/")), \
            f"真实行丢了知乎原文链接：{x.get('url')}"


def test_real_external_id_matches_shipped_corpus(c):
    """落库 external_id 必须是随包语料里的接口 ContentID，不是 corpus-{空间}-{序号}。"""
    from backend.saas import real_corpus as RC
    from backend.saas.database import SessionLocal
    from backend.saas.models import Mention
    from sqlalchemy import select
    H, d = _demo(c, "b240000000002")
    c.get("/api/v1/mentions?limit=1", headers=H)
    want = {str(e["external_id"]) for e in RC.doc()["spaces"]["dji"]["entries"]}
    with SessionLocal() as s:
        got = set(s.execute(select(Mention.external_id).where(Mention.org_id == d["org_id"])).scalars())
    assert got and got <= want, f"落库 external_id 不在随包真实语料里：{sorted(got - want)[:3]}"
    assert not any(x.startswith(("corpus-", "demo-")) for x in got)


def test_published_at_is_real_history_not_load_time(c):
    """发布时间必须是真实历史分布，绝不能被 now- 偏移合成成「最近几天」。"""
    H, _ = _demo(c, "b240000000003")
    items = c.get("/api/v1/mentions?limit=100", headers=H).json()["items"]
    pubs = [dt.datetime.fromisoformat(x["published_at"]) for x in items if x.get("published_at")]
    assert len(pubs) >= 90, "真实语料 published_at 覆盖率应接近 100%"
    assert (max(pubs) - min(pubs)).days > 30, "发布时间被压成同一窗口，疑似 now- 偏移合成"
    created = {x["created_at"][:10] for x in items}
    assert len(created) == 1, "created_at 应是本次装载时刻（同一天）"
    assert len({p.date() for p in pubs}) > 10, "published_at 与 created_at 必须是两套语义"


# ---------------- ④ 来源声明与登录页文案 ----------------

def test_notice_follows_actual_source(c):
    """全真实时 notice 必须是真实采集声明，绝不能还挂「原创虚构」。"""
    H, d = _demo(c, "b240000000004")
    assert "原创虚构" not in (d.get("notice") or ""), "登录返回仍宣称虚构"
    assert "真实" in (d.get("notice") or "")
    m = c.get("/api/v1/mentions?limit=1", headers=H).json()
    assert "原创虚构" not in (m.get("notice") or "")
    ov = c.get("/api/v1/orgs/overview", headers=H).json()
    assert "原创虚构" not in (ov.get("notice") or ""), "跨空间总榜仍按「是沙盒空间」猜来源"
    h = c.get("/api/v1/hot-topics?limit=5", headers=H).json()
    assert h["seeded_demo"] is False and "原创虚构" not in (h.get("notice") or "")


def test_landing_copy_promises_only_what_ships():
    """登录页不得再写死「2790 条原创虚构」；必须如实披露三处接口边界。"""
    js = (ROOT / "webapp/app.js").read_text(encoding="utf-8")
    assert "2790 条原创虚构" not in js and "原创虚构内容、条目 url 一律留空" not in js
    for kw in ("未返回热度", "摘要", "模板草稿"):
        assert kw in js, f"登录页缺少边界披露：{kw}"


# ---------------- ⑤⑥ 缺失 ≠ 0，且不编造署名 ----------------

def test_real_hot_topics_missing_fields_are_null(c):
    """真实 hot_list 不返回热度/极化度 → 必须是 null，不是 0。"""
    H, _ = _demo(c, "b240000000005")
    h = c.get("/api/v1/hot-topics?limit=100", headers=H).json()
    assert h["total"] >= 30
    for t in h["items"]:
        assert t["is_demo"] is False and t["url"], "热榜话题必须真实且带链接"
        assert t["heat"] is None, f"热度未返回却投影 {t['heat']}（缺失冒充 0）"
        assert t["polarization"] is None, f"极化度未返回却投影 {t['polarization']}"


def test_real_opinions_do_not_invent_author_or_interactions(c):
    """question_answers 只给摘要+链接：作者/赞同/评论数一律 null，绝不补 0 或编署名。"""
    H, _ = _demo(c, "b240000000006")
    h = c.get("/api/v1/hot-topics?limit=5", headers=H).json()
    ops = [o for t in h["items"] for o in t["opinions"]]
    assert ops, "真实热榜必须带真实回答作为观点"
    for o in ops:
        assert o.get("external_id") and not str(o["external_id"]).startswith(("corpus-", "demo-"))
        assert o["is_demo"] is False and "zhihu.com" in (o.get("url") or "")
        assert o.get("is_summary") is True, "接口给的是摘要，必须标明不是全文"
        assert o.get("author") is None, "接口未返回作者，绝不编署名"
        assert o.get("upvotes") is None and o.get("comment_count") is None, "缺失互动数绝不补 0"


def test_no_fabricated_zhihu_user_fallback():
    """前端不得用「@知乎用户」兜底缺失作者 —— 那是给真实内容安一个假马甲。

    这里不能用 _code()：它走 ast.parse，只吃 Python。JS 按整行 // 注释过滤即可。
    """
    for p in sorted((ROOT / "webapp").glob("*.js")):
        for i, ln in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if ln.lstrip().startswith("//"):
                continue
            assert '|| "知乎用户"' not in ln, f"{p.name}:{i} 仍用「@知乎用户」兜底缺失作者"


def test_unnamed_authors_are_disclosed_not_faked(c):
    """热榜广场答主榜诚实为空，但必须披露被排除条数与原因。"""
    H, d = _demo(c, "b240000000007")
    hp = next(o for o in d["orgs"] if o["name"].startswith("热榜"))
    H2 = {"Authorization": H["Authorization"], "X-Org-Id": str(hp["id"])}
    c.get("/api/v1/mentions?limit=1", headers=H2)          # 触发懒加载
    k = c.get("/api/v1/intelligence/kols", headers=H2).json()
    assert k["total_authors"] == 0, "接口未返回作者，不得凭空聚合出一个答主"
    assert k["authors_unreturned"] > 0 and "未返回作者" in k["authors_unreturned_note"]
    js = (ROOT / "webapp/intel.js").read_text(encoding="utf-8")
    assert "authors_unreturned_note" in js, "前端必须渲染该披露，且与后端同源"


# ---------------- ⑦⑧ 事件聚类与简报来源 ----------------

def test_spike_alert_does_not_fake_event_clustering(c):
    """真实语料 event_key 全空：爆发告警不得把「全部负面」谎报成单一事件集中发酵。"""
    from backend.saas.database import SessionLocal
    from backend.saas.models import Alert
    from sqlalchemy import select
    H, d = _demo(c, "b240000000008")
    with SessionLocal() as s:
        msgs = list(s.execute(select(Alert.message).where(Alert.org_id == d["org_id"],
                                                        Alert.kind == "spike")).scalars())
    assert msgs, "首屏空间应有爆发告警"
    for m in msgs:
        assert "事件" not in m or "未做事件聚类" in m, f"无事件标识却宣称事件聚类：{m}"
        assert "未做事件聚类" in m, "必须显式说明未聚类"
        assert "None" not in m, f"缺失赞同被字面印成 None：{m}"


def test_report_period_matches_actual_snapshot_span(c):
    """报告周期不得拿装载月份冒充「这一个月的舆情」。

    品牌空间是十年历史快照 → 周期必须是 published_at 的真实跨度；
    热榜广场的 question_answers 不返回发布时间 → 必须写「发布时间未返回」，不是当月。
    """
    H, d = _demo(c, "b240000000014")
    reps = c.get("/api/v1/reports", headers=H).json()["items"]
    assert "~" in reps[0]["period"] and "历史快照" in reps[0]["period"], reps[0]["period"]
    hp = next(o for o in d["orgs"] if o["name"].startswith("热榜"))
    H2 = {"Authorization": H["Authorization"], "X-Org-Id": str(hp["id"])}
    c.get("/api/v1/mentions?limit=1", headers=H2)
    r2 = c.get("/api/v1/reports", headers=H2).json()["items"]
    assert r2[0]["period"] == "发布时间未返回", r2[0]["period"]
    # 热榜广场的来源声明必须是 hot_list + question_answers，不能套品牌的 zhihu_search 声明
    assert "question_answers" in (r2[0]["summary"].get("notice") or "")
    assert "zhihu_search" not in (r2[0]["summary"].get("notice") or "")


def test_template_brief_keeps_source_label(c):
    """简报正文是模板草稿：demo=False 之后仍必须显式标注，不能冒充大模型输出。"""
    H, _ = _demo(c, "b240000000009")
    reps = c.get("/api/v1/reports", headers=H).json()["items"]
    assert reps
    sm = reps[0]["summary"]
    assert sm["demo"] is False and sm["brief_source"] == "template"
    assert sm["brief"]["source"] == "template"
    assert "真实" in (sm.get("notice") or "") and "原创虚构" not in (sm.get("notice") or "")


# ---------------- ⑨ 虚构档案与兜底分支必须仍然自洽 ----------------

def test_fiction_archive_gates_untouched():
    """虚构档案的构造保证必须仍然成立 —— 质检闸门不许为了换源被放宽。"""
    from backend.saas import seed_corpus as S
    es = S.all_entries()
    assert len(es) == 2790
    assert all(not e.get("url") for e in es), "虚构条目 url 必须一律留空"
    assert all(not e.get("external_id") for e in es), "虚构条目不得带接口 external_id"
    S.assert_quality()
    S.assert_depth()


def test_fiction_fallback_branch_still_seeds(c, monkeypatch):
    """真实语料缺失时逐空间回退虚构档案：这条兜底分支随包仍在，必须可用且标注正确。"""
    from backend.saas import real_corpus as RC
    from backend.saas import seed_corpus as S
    monkeypatch.setattr(RC, "available", lambda: False)
    monkeypatch.setattr(S, "load_real_hot", lambda: {})
    assert S.real_serving() is False
    assert "原创虚构" in S.corpus_notice()
    H, d = _demo(c, "b240000000010")
    m = c.get("/api/v1/mentions?limit=20", headers=H).json()
    assert m["total"] > 0 and m["demo_total"] == m["total"], "兜底分支必须全虚构且全部标注"
    assert all(x["is_demo"] is True and not x.get("url") for x in m["items"])
    assert "原创虚构" in (m.get("notice") or "")


def test_serve_and_space_entries_are_separate_paths():
    """落库路径与质检路径必须是两套函数，否则真实语料会去撞虚构语料的构造保证。"""
    src = _code(ROOT / "backend/saas/seed_corpus.py")
    assert "def serve_entries(" in src and "def serve_hot_topics(" in src
    assert "entries = serve_entries(space[" in src, "seed_space 必须走 serve_entries"
    # 质检函数仍读虚构档案
    assert "def quality_report()" in src and "space_entries(s[\"key\"])" in src


# ---------------- 迁移：缺失必须能存 NULL ----------------

def test_missing_value_columns_are_nullable():
    """接口未返回的字段必须能存 NULL；从前 NOT NULL default 0 逼着写 0。"""
    from backend.saas.models import HotTopic, Mention
    for col in (HotTopic.__table__.c.heat, HotTopic.__table__.c.polarization,
                Mention.__table__.c.comment_count, Mention.__table__.c.collections):
        assert col.nullable is True, f"{col} 仍为 NOT NULL，缺失只能被迫写 0"


def test_relax_not_null_migration_is_idempotent_and_lossless(tmp_path):
    """旧库去 NOT NULL 重建：保数据、保外键、保索引、可重跑，且不留临时表。"""
    import os
    from sqlalchemy import create_engine, MetaData
    from sqlalchemy.orm import Session
    from backend.saas import models as M
    from backend.saas.database import Base, _relax_not_null
    db = tmp_path / "old.db"
    old = create_engine("sqlite:///" + db.as_posix())
    md = MetaData()
    for t in Base.metadata.tables.values():
        t.to_metadata(md)
    for tn, cn in (("hot_topics", "heat"), ("hot_topics", "polarization"),
                   ("mentions", "comment_count"), ("mentions", "collections")):
        md.tables[tn].c[cn].nullable = False
    md.create_all(old)
    with Session(old) as s:
        o = M.Organization(name="o", slug="o", plan="pro"); s.add(o); s.flush()
        mon = M.Monitor(org_id=o.id, name="m", brand="b"); s.add(mon); s.flush()
        s.add(M.HotTopic(org_id=o.id, title="旧虚构话题", category="财经", heat=26500000,
                         polarization=0.86, summary="s", is_demo=True))
        m1 = M.Mention(org_id=o.id, monitor_id=mon.id, external_id="corpus-dji-0", title="t",
                       content="正文", comment_count=3705, collections=12)
        s.add(m1); s.flush()
        s.add(M.Alert(org_id=o.id, mention_id=m1.id, kind="risk", severity="high", message="m"))
        s.commit()
    old.dispose()

    # _relax_not_null 走模块级 engine，这里直接对临时库跑同一套 SQL 逻辑
    import backend.saas.database as D
    saved = D.engine
    try:
        D.engine = create_engine("sqlite:///" + db.as_posix())
        _relax_not_null(("hot_topics", ("heat", "polarization")),
                        ("mentions", ("comment_count", "collections")))
        _relax_not_null(("hot_topics", ("heat", "polarization")),
                        ("mentions", ("comment_count", "collections")))   # 幂等
        with D.engine.connect() as conn:
            for tn, cols in (("hot_topics", ("heat", "polarization")),
                             ("mentions", ("comment_count", "collections"))):
                info = {r[1]: r[3] for r in conn.exec_driver_sql(f"PRAGMA table_info({tn})")}
                assert all(info[c] == 0 for c in cols), f"{tn} 去 NOT NULL 失败"
            assert conn.exec_driver_sql("SELECT heat FROM hot_topics WHERE id=1").scalar() == 26500000
            assert conn.exec_driver_sql("SELECT comment_count FROM mentions WHERE id=1").scalar() == 3705
            assert conn.exec_driver_sql("SELECT collections FROM mentions WHERE id=1").scalar() == 12
            assert not list(conn.exec_driver_sql("PRAGMA foreign_key_check")), "重建后外键悬空"
            fk = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name='alerts'").scalar()
            assert "REFERENCES mentions" in fk and "relaxed" not in fk, "外键被改写到临时表"
            assert not [r[0] for r in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE name LIKE '%relaxed%'")], "留下临时表"
            idx = [r[0] for r in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='hot_topics'")]
            assert "ix_hot_topics_org_id" in idx, "重建后索引丢失"
    finally:
        D.engine.dispose()
        D.engine = saved


# ---------------- 体积与投影分层 ----------------

def test_lean_projection_drops_bulk_keeps_provenance(c):
    """lean 列表投影砍重复 title 与证据数组，但真实链接与判定依据一条不少。"""
    H, _ = _demo(c, "b240000000011")
    r = c.get("/api/v1/hot-topics?limit=20", headers=H)
    assert len(r.content) < 98304, f"热榜默认页 {len(r.content)} B 撞穿 96 KB 闸门"
    t = r.json()["items"][0]
    o = t["opinions"][0]
    assert "title" not in o and "ad_evidence" not in o, "lean 投影仍带重复标题/证据数组"
    assert o.get("url") and o.get("external_id"), "lean 投影丢了溯源键"
    one = c.get(f"/api/v1/hot-topics/{t['id']}", headers=H).json()
    assert "title" in one["opinions"][0], "详情必须全量透传"


def test_kols_payload_within_budget(c):
    H, d = _demo(c, "b240000000012")
    r = c.get("/api/v1/intelligence/kols", headers=H)
    assert len(r.content) < 98304, f"KOL 默认响应 {len(r.content)} B 撞穿 96 KB 闸门"
    tm = r.json()["kols"][0]["top_mention"]
    # _ev_top **无条件** pop 掉 ad_evidence / authenticity_reason（体积闸门），
    # 所以原来那句 `len(tm.get("ad_evidence") or []) <= 3` 恒真、一次没验到裁剪。
    # 卡面守「确实剥掉了」；3×60 的裁剪在 post_meta 那条路径上是活的，去危机证据行上验。
    assert "ad_evidence" not in tm and "authenticity_reason" not in tm, \
        "KOL 卡面不该带证据数组与判定理由，会撞穿体积闸门"
    ev = c.get("/api/v1/intelligence/events", headers=H).json()["events"]
    quotes = [q for e in ev for q in (e.get("top_quotes") or [])]
    assert quotes, "危机证据行为空，裁剪闸门失去样本"
    assert all(len(q.get("ad_evidence") or []) <= 3 for q in quotes), "证据数组必须截到 3 条"
    evs = [s for q in quotes for s in (q.get("ad_evidence") or [])]
    assert evs, "危机证据行不带任何推广证据，3×60 裁剪无从验证（闸门会退化成恒真）"
    assert all(len(s) <= 60 for s in evs), "单条证据必须截到 60 字（57+…）"


def test_voc_dimension_keywords_stay_industry_specific(c):
    """茶饮空间的 VOC 不得出现无人机专有维度 —— 通用商业词必须从关键词表剔除。"""
    from backend.saas.intelligence import _DIMENSIONS
    kw = next(v for k, _n, v in _DIMENSIONS if k == "obstacle")
    for generic in ("视觉", "感知", "误判", "失控", "障碍", "坠", "安全", "事故"):
        assert generic not in kw, f"避障维度仍含跨行业通用词 {generic}"
    H, d = _demo(c, "b240000000013")
    ch = next(o for o in d["orgs"] if o["name"].startswith("霸王"))
    H2 = {"Authorization": H["Authorization"], "X-Org-Id": str(ch["id"])}
    c.get("/api/v1/mentions?limit=1", headers=H2)
    v = c.get("/api/v1/intelligence/voc", headers=H2).json()
    dims = {x["dimension"] for x in v["defects"]}
    assert not (dims & {"避障安全", "影像画质", "抽卡与概率", "智驾能力"}), f"茶饮 VOC 混入跨行业维度：{dims}"

# ---------------- ⑩ 来源声明必须指名**真实用的那个接口** ----------------
# 品牌长文走 zhihu_search；热榜话题走 hot_list、观点走 question_answers。
# 换源时容易只改数据不改声明：热榜页照抄 real_corpus.NOTICE，于是页面白纸黑字写着
# 「全部条目来自 zhihu_search 官方接口」——那是对评委作错误的来源声明（2026-12-06 实拍）。

def _hot_org(H, d):
    # 沙盒组织名 = 空间 short + 后缀，不是 SPACES 里的 name（_demo_payload.rank 按 short 前缀排序）
    o = next(o for o in d["orgs"] if o["name"].startswith("热榜广场"))
    return {"Authorization": H["Authorization"], "X-Org-Id": str(o["id"])}


def test_hot_topics_notice_names_hot_list_not_zhihu_search(c):
    H, d = _demo(c, "b240000000014")
    HH = _hot_org(H, d)
    n = c.get("/api/v1/hot-topics?limit=5", headers=HH).json()["notice"]
    assert "hot_list" in n and "question_answers" in n, f"热榜声明没点名真实接口：{n}"
    assert "zhihu_search" not in n, f"热榜页挂了品牌语料的接口名：{n}"
    assert "原创虚构" not in n and "摘要" in n


def test_hot_refresh_notice_names_hot_list_not_zhihu_search(c):
    H, d = _demo(c, "b240000000015")
    HH = _hot_org(H, d)
    c.get("/api/v1/hot-topics?limit=1", headers=HH)
    r = c.post("/api/v1/hot-topics/refresh", headers=HH)
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    assert j["demo"] is False and j["count"] > 0
    assert "hot_list" in j["notice"] and "zhihu_search" not in j["notice"], j["notice"]


def test_mentions_notice_is_source_specific_per_space(c):
    """品牌空间的提及声明只说 zhihu_search，热榜空间只说 hot_list/question_answers。"""
    H, d = _demo(c, "b240000000016")
    brand = next(o for o in d["orgs"] if o["name"].startswith("大疆"))
    HB = {"Authorization": H["Authorization"], "X-Org-Id": str(brand["id"])}
    nb = c.get("/api/v1/mentions?limit=1", headers=HB).json()["notice"]
    assert "zhihu_search" in nb and "question_answers" not in nb, nb
    nh = c.get("/api/v1/mentions?limit=1", headers=_hot_org(H, d)).json()["notice"]
    assert "question_answers" in nh and "zhihu_search" not in nh, nh


def test_notice_helpers_never_cross_interface_names(monkeypatch):
    """兜底路径也不许串接口名：没随包 real_hot.json 时热榜声明退到 HOT_REAL_NOTICE，
    而不是退到 real_corpus.NOTICE（那正是漏打包时最容易说错的一句）。"""
    from backend.saas import seed_corpus as S
    monkeypatch.setattr(S, "load_real_hot", lambda: {})
    assert "zhihu_search" not in S.hot_real_notice()
    assert "hot_list" in S.hot_real_notice()
    assert "zhihu_search" not in S.serve_hot_notice(0, 1)
    assert "zhihu_search" not in S.mentions_notice(0, 0, 5)
    # 混合库：虚构 + 真实两条都要说，且各自只点自己的接口
    mixed = S.mentions_notice(3, 4, 5)
    assert "原创虚构" in mixed and "zhihu_search" in mixed and "question_answers" in mixed
    both = S.serve_hot_notice(1, 1)
    assert "原创虚构" in both and "hot_list" in both and "zhihu_search" not in both


def test_mentions_notice_follows_the_source_filter(c):
    """混合组织下，声明必须描述**本次响应里真有什么**，不是组织里有什么。

    ?demo=true 只剩虚构行时再印「全部条目来自 zhihu_search 官方接口」就是说假话；
    ?demo=false 只剩真实行时再印「原创虚构」同理。不传筛选才两条都说。
    """
    from sqlalchemy import select
    from backend.saas import services
    from backend.saas.database import SessionLocal
    from backend.saas.models import Monitor
    H, _ = _demo(c, "b240000000017")
    db = SessionLocal()
    try:
        mon = db.execute(select(Monitor).where(Monitor.org_id == int(H["X-Org-Id"]))).scalars().first()
        assert mon is not None and services.seed_demo(db, mon) > 0
    finally:
        db.close()
    both = c.get("/api/v1/mentions?limit=1", headers=H).json()["notice"]
    assert "原创虚构" in both and "zhihu_search" in both, both
    only_f = c.get("/api/v1/mentions?limit=1&demo=true", headers=H).json()["notice"]
    assert "原创虚构" in only_f and "zhihu_search" not in only_f, only_f
    only_r = c.get("/api/v1/mentions?limit=1&demo=false", headers=H).json()["notice"]
    assert "zhihu_search" in only_r and "原创虚构" not in only_r, only_r


def test_full_opinion_lookup_keys_on_content_token_not_null_author():
    """「查看全文」回拉后必须按 ContentToken/链接定位那一条，不能按 作者+赞同。

    真实 question_answers 的 author 与 upvotes 恒为 null（150/150），
    `x.author === o.author && rpNum(x.upvotes) === rpNum(o.upvotes)` 于是恒真，
    ops.find 永远返回 ops[0] —— 点第 2~5 条会弹出第 1 条的正文与**原帖链接**，
    把甲回答冒充成乙回答。这是换源直接引出的缺陷，不是历史问题。
    """
    src = (ROOT / "webapp" / "pages.js").read_text(encoding="utf-8")
    i = src.index("async function fetchFullOpinion(")
    body = src[i:src.index("\n  }", i)]
    code = "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("//"))
    assert "x.external_id" in code, "回拉定位没有用接口 ContentToken 当主键"
    assert "x.url" in code, "回拉定位缺少真实链接兜底"
    # 作者+赞同 只允许作为**两者都非 null** 时的最后兜底（虚构档案没有 external_id/url）
    if "x.author === o.author" in code:
        assert "o.author != null && o.upvotes != null" in code, \
            "作者+赞同 兜底未加非空守卫，真实热榜下会恒命中第一条"
    # 主键必须排在作者兜底之前
    if "x.author === o.author" in code:
        assert code.index("x.external_id") < code.index("x.author === o.author")


# ---------------- ⑪ 补上换源后失去样本的三个守卫 ----------------
# 真实 hot_list 不返回 heat、真实语料 event_key 条条为空、入选维度必有我方提及 ——
# 三处旧断言因此恒真（守卫在，样本没了）。下面用**已知值**把样本补回来，
# 而不是把断言放宽。

def test_heat_desc_order_with_known_values(c):
    """热度倒序 + 跨页整体倒序：真实热榜 heat 全 NULL，`known == sorted(known)` 恒真。

    这里往同一组织注入已知 heat，让排序断言真的有样本；
    NULL 在 SQLite DESC 下排最后，兜底键 id 升序保证分页不漂。
    """
    from backend.saas.database import SessionLocal
    from backend.saas.models import HotTopic
    H, d = _demo(c, "b240000000018")
    oid = int(H["X-Org-Id"])
    db = SessionLocal()
    try:
        db.query(HotTopic).filter(HotTopic.org_id == oid).delete()
        for i, h in enumerate([100, None, 500, None, 300]):
            db.add(HotTopic(org_id=oid, title=f"[排序样本] {i}", category="知乎热榜",
                            heat=h, polarization=None, summary="", url=None,
                            related_brands=[], opinions=[], is_demo=False))
        db.commit()
    finally:
        db.close()
    items = c.get("/api/v1/hot-topics?limit=100", headers=H).json()["items"]
    assert [t["heat"] for t in items] == [500, 300, 100, None, None], "热度必须倒序、NULL 排最后"
    a = c.get("/api/v1/hot-topics?limit=2&offset=0", headers=H).json()["items"]
    b = c.get("/api/v1/hot-topics?limit=2&offset=2", headers=H).json()["items"]
    assert [t["heat"] for t in a + b] == [500, 300, 100, None], "跨页必须整体倒序"
    assert {t["id"] for t in a}.isdisjoint({t["id"] for t in b}), "翻页出现重复话题"


def test_real_corpus_events_are_all_auto_clustered(c):
    """真实语料 event_key 条条为空 → 事件只能是 evt_auto_ 自动归簇，不得凭空造显式事件键。

    这条补的是 test_saas 那处外部对账在真实语料上失去样本后的缺口：
    对账本身改挂 fiction_serving（虚构档案才有显式 key），真实路径在这里守。
    """
    H, d = _demo(c, "b240000000019")
    j = c.get("/api/v1/intelligence/events", headers=H).json()
    evs = j["events"]
    assert evs, "真实语料应能按主题自动归簇出危机事件"
    assert all(e["key"].startswith("evt_auto_") for e in evs), \
        "真实语料没有 event_key，出现非 evt_auto_ 键就是凭空造的"
    assert all(1 <= e["mention_count"] <= j["total_mentions"] for e in evs)
    assert sum(e["mention_count"] for e in evs) <= j["total_mentions"], "聚类总数不得超过库内提及"


def test_brand_local_never_scores_without_mentions():
    """「无提及不得编造分数」的直接守卫。

    battlecard 里 `if dim["us_mentions"] == 0` 恒不成立（入选维度必有我方提及，
    且 fallback_global=True 会退回全文分句），那条守卫在端点层永远跑不到。
    这里直接对打分函数喂空输入，两种分母口径都必须不出分。
    """
    from backend.saas.intelligence import _brand_local
    for fb in (True, False):
        sc, rows = _brand_local([], "大疆", fallback_global=fb)
        assert sc is None, f"fallback_global={fb} 时无提及仍出了分"
        assert rows == []


# ---------------- ⑫ 情感/风险/主题不得由代码默认值冒充已分析 ----------------
# 实测踩过：随包热榜 150 条 sentiment 全 neutral、score 全 0.0、risk 全 low、
# risk_reason 全空、topics 全空 —— 恰好等于 analyze_mention 里五个 r.get 的默认值。
# 原始响应只有 authenticity 四键（rubric 篇幅压倒了其余指令），其余五项被静默填默认。
# 品牌 2959 条同函数却给出 58 种分值、topics 仅 3 条为空，对照即证。

def test_analyze_mention_rejects_missing_judgment_fields(monkeypatch):
    from backend.saas import services as S
    from backend.llm import LLMError, LLMConfig
    base = {"ad_ratio": 0.0, "ad_evidence": [], "authenticity": "real_user",
            "authenticity_reason": "无推广内容"}
    full = {**base, "sentiment": "negative", "sentiment_score": -0.5,
            "risk_level": "medium", "risk_reason": "", "topics": []}
    cfg = LLMConfig(api_key="x", base_url="https://example.invalid/v1", model="m")
    monkeypatch.setattr(S, "chat_json", lambda *a, **k: dict(full))
    out = S.analyze_mention("正文", "品牌", [], None, cfg)
    # 「值为空」是合法判定结果，不得误伤：空 risk_reason / 空 topics 必须放行
    assert out["sentiment"] == "negative" and out["risk_reason"] == "" and out["topics"] == []
    # 「键缺失」才是没判：逐项抽掉都必须响亮失败，绝不回落默认值
    for k in ("sentiment", "sentiment_score", "risk_level", "risk_reason", "topics"):
        bad = {kk: vv for kk, vv in full.items() if kk != k}
        monkeypatch.setattr(S, "chat_json", lambda *a, _b=bad, **kw: dict(_b))
        with pytest.raises(LLMError):
            S.analyze_mention("正文", "品牌", [], None, cfg)


def test_hot_opinion_labels_are_not_code_defaults():
    """随包热榜的情感/风险/主题必须是判出来的，不是填出来的。"""
    import json
    doc = json.loads((ROOT / "backend/saas/real_hot.json").read_text(encoding="utf-8"))
    ops = [o for t in doc["topics"] for o in t["opinions"]]
    assert ops, "随包热榜观点为空"
    assert len({o["sentiment_score"] for o in ops}) > 1, \
        "全部 sentiment_score 相同（0.0）＝ analyze_mention 的默认值，不是判定"
    assert any(o["sentiment"] != "neutral" for o in ops), "150 条真实回答不可能全中性"
    assert any((o.get("risk_reason") or "").strip() for o in ops), "风险理由全空＝默认值"
    with_topics = sum(1 for o in ops if o.get("topics"))
    assert with_topics >= len(ops) * 0.8, f"仅 {with_topics}/{len(ops)} 条有主题，疑似默认空列表"


def test_hot_crisis_quotes_never_render_missing_upvotes_as_zero(c):
    """热榜观点进入危机/VOC 证据行后，缺失赞同必须仍是 null，不得零填。

    重判前热榜 150 条全中性、无主题 → 结构性进不了 crisis/VOC，这个缺陷是**休眠**的；
    情感判对之后（53 条负面 + 主题齐全）它们真的进了证据行，
    `int(m.upvotes or 0)` 于是把「接口未返回」渲染成「▲ 0」——缺失冒充 0。
    前端 intel.js 的 `q.upvotes != null` 守卫只有拿到 null 才生效。
    """
    H, d = _demo(c, "b240000000020")
    HH = _hot_org(H, d)
    c.get("/api/v1/mentions?limit=1", headers=HH)
    ev = c.get("/api/v1/intelligence/events", headers=HH).json()["events"]
    quotes = [q for e in ev for q in (e.get("top_quotes") or [])]
    assert quotes, "热榜已能自动归簇，证据行不该为空（为空则本闸门失去样本）"
    assert all(q["upvotes"] is None for q in quotes), \
        "question_answers 不返回赞同，证据行必须保持 null，绝不零填"

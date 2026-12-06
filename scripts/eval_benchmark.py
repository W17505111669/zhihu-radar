"""舆情雷达 · 可复现量化评测基准。

两种模式：
  离线基准（默认，直接可跑，不消耗任何 API）：
      python scripts/eval_benchmark.py
  真实 LLM 联调（配置 LLM_API_KEY 后加 --real 或设 EVAL_REAL=1；弹药仍用演示提及，不调用知乎接口）：
      python scripts/eval_benchmark.py --real

量化验证 6 组核心指标，全部调用产品真实代码（services.* / intelligence.* / copilot.*），绝不伪造数字：
  1. 影响力加权敏感度（声量负面占比 vs log2(赞同+2) 加权负面占比的预警增益）
  2. 反幻觉原文接地拦截率（正常引用/幽灵ID/篡改字句/空串/跨答案拼接 对抗集）
  3. 红蓝二轮复测风险降幅 + 3-Agent 并发加速比（真并行 vs 串行实测耗时）
  4. Webhook SSRF 防护拦截率（内网IP/非白名单域名/HTTP 协议）
  5. 深度情报工作台（危机聚类 / Battlecard / VOC / KOL / RAG 角标溯源 / 四渠道弹药包）
  6. V9 加固对抗集（情感词典复合词误命中 / 角标变体 / 长文字数硬约束 /
     Battlecard 小样本闸门 / VOC 型号归属 / 公开占位密钥拒绝）

输出 Markdown 表格到 stdout，并写入 docs/评测基准.md。
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 独立评测库（导入 app 前设置，绝不碰生产/测试库）
_DBF = os.path.join(tempfile.gettempdir(), "radar_eval.db")
os.environ["DATABASE_URL"] = "sqlite:///" + _DBF.replace("\\", "/")
os.environ.setdefault("JWT_SECRET", "eval-secret-key-at-least-32-bytes-long-xxxx")
for _sfx in ("", "-wal", "-shm"):
    if os.path.exists(_DBF + _sfx):
        os.remove(_DBF + _sfx)

from backend.saas import services  # noqa: E402
from backend.saas.database import SessionLocal, init_db  # noqa: E402
from backend.saas.models import Organization, Monitor  # noqa: E402
from backend.llm import LLMConfig  # noqa: E402


def _pct(x: float) -> str:
    return f"{round(x * 100, 1)}%"


# ---------------- 指标 1：影响力加权敏感度 ----------------
def bench_influence():
    rows = []
    # 场景 A：真实大疆无人机演示数据
    data = services._DEMO_DRONE
    plain = sum(1 for d in data if d[3] == "negative") / len(data)
    wt = sum(services.influence_weight(d[2]) for d in data)
    wn = sum(services.influence_weight(d[2]) for d in data if d[3] == "negative")
    weighted = wn / wt
    rows.append(("大疆无人机真实演示集(10条)", len(data), plain, weighted, weighted - plain))
    # 场景 B：极端高赞维权（1 条 5 万赞维权 + 9 条百赞好评）——声量掩盖的隐性危机
    extreme = [("维权", 50000, "negative")] + [("好评", 100, "positive")] * 9
    plain_b = sum(1 for d in extreme if d[2] == "negative") / len(extreme)
    wt_b = sum(services.influence_weight(d[1]) for d in extreme)
    wn_b = sum(services.influence_weight(d[1]) for d in extreme if d[2] == "negative")
    weighted_b = wn_b / wt_b
    rows.append(("极端高赞维权(1×5万赞 vs 9×百赞)", len(extreme), plain_b, weighted_b, weighted_b - plain_b))
    md = ["| 场景 | 样本 | 声量负面占比 | 影响力加权负面占比 | 预警增益 |",
          "|---|---|---|---|---|"]
    for name, n, p, w, g in rows:
        md.append(f"| {name} | {n} | {_pct(p)} | **{_pct(w)}** | **+{round(g * 100, 1)}pp** |")
    md.append("")
    md.append("> 结论：高赞大 V/维权帖的负面被普通声量占比稀释；log₂(赞同+2) 加权后负面占比显著抬升，"
              "极端场景下从 10% 拉升到 20%+，提前暴露「声量小但影响力大」的隐性危机。")
    return "\n".join(md), rows


# ---------------- 指标 2：反幻觉原文接地拦截率 ----------------
def bench_grounding():
    valid = {"a1": "避障在逆光下直接失效，炸机了，官方说是操作问题",
             "a2": "画质和云台稳定性真的强，出片率很高",
             "en": "therapist apart nowhere",
             "mix": "大疆客服是 therapist"}
    cases = [
        ("正常引用（应保留）", "a1", "避障在逆光下直接失效", True),
        ("换行拼接原文（应保留）", "a1", "避障在逆光下\n直接失效", True),
        ("幽灵 ID（应拦截）", "ghost999", "避障在逆光下直接失效", False),
        ("篡改字句（应拦截）", "a1", "避障在顺光下完全正常", False),
        ("空字符串（应拦截）", "a1", "   ", False),
        ("跨答案拼接（应拦截）", "a2", "避障在逆光下直接失效", False),
        ("拉丁词边界 the rapist（应拦截）", "en", "the rapist", False),
        ("拉丁词边界 a part（应拦截）", "en", "a part", False),
        ("中英混排 the rapist（应拦截）", "mix", "the rapist", False),
        ("纯拉丁子串 rapist⊂therapist（应拦截）", "en", "rapist", False),
        ("单字刷接地率「的」（应拦截）", "a2", "的", False),
        ("标点刷接地率「，」（应拦截）", "a1", "，", False),
        ("两字刷接地率「官方」（应拦截）", "a1", "官方", False),
        ("非字符串 quote（应拦截且不崩溃）", "a1", 123, False),
    ]
    md = ["| 对抗用例 | 来源ID | 期望接地 | 实际接地 | 判定 |", "|---|---|---|---|---|"]
    bad_total = bad_blocked = good_total = good_kept = 0
    for name, aid, quote, expect in cases:
        got = services.quote_grounded(quote, aid, valid)
        ok = (got == expect)
        md.append(f"| {name} | {aid} | {'是' if expect else '否'} | {'是' if got else '否'} | {'✓' if ok else '✗ 误判'} |")
        if expect:
            good_total += 1; good_kept += 1 if got else 0
        else:
            bad_total += 1; bad_blocked += 1 if not got else 0
    rate = bad_blocked / bad_total if bad_total else 1.0
    md.append("")
    md.append(f"> 结论：幻觉/篡改/幽灵引用拦截率 **{_pct(rate)}**（{bad_blocked}/{bad_total}），"
              f"正常引用保留率 **{_pct(good_kept / good_total if good_total else 1)}**（{good_kept}/{good_total}）。"
              "空串与幽灵 ID 均不计入接地率。")
    return "\n".join(md), rate


# ---------------- 指标 3：红蓝二轮复测风险降幅 + 并发加速比 ----------------
_LATENCY = 0.25


def _mock_chat_json(system, user, cfg, **kw):
    """离线模拟 LLM：注入真实可测的网络延迟。风险分为模拟常量（非真实模型能力）；
    加权均值与并发耗时由产品代码真实计算。按调用阶段返回结构化 JSON。"""
    time.sleep(_LATENCY)
    if "复测" in system:   # Round 2 红队复测
        return {"retest_comment": "终版给出具体版本+日期+全额理赔，基本堵住攻击点。", "risk_score": 12, "resolved": True}
    if "蓝队" in system:   # 蓝队事实核验 + 改写
        return {"fact_check": [{"issue": "逆光避障失效", "verdict": "产品缺陷", "action": "补偿/修复", "basis": "官方事实卡"}],
                "rewrite": "确认 v2.3.0 固件帧丢失缺陷，v2.3.1 于 5/31 推送，受影响批次免费换新+全额理赔。",
                "fixes": ["删除甩锅空话", "给出可核查承诺"], "removed_phrases": ["技术不甩锅"], "added_commitments": ["全额理赔"]}
    # Round 1 红队挑刺（87 与演示 pr_redteam_demo 加权结果一致）
    return {"attack": "高赞恶评模拟：赔偿到底给不给准话？", "landmine": "技术不甩锅，责任不推诿", "risk_score": 87, "fact_gap": "回避赔偿与时间表"}


def bench_redteam(real: bool):
    init_db()
    db = SessionLocal()
    try:
        o = Organization(name="评测品牌", slug="eval-rt-" + str(int(time.time() * 1000))[-8:], plan="pro")
        db.add(o); db.commit()
        mon = Monitor(org_id=o.id, name="大疆口碑", brand="大疆", competitors=["影石"])
        db.add(mon); db.commit()
        services.seed_demo(db, mon)
        draft = "已确认逆光场景下视觉传感器动态范围不足是主因，将推送固件并上线安全指南短视频。技术不甩锅，责任不推诿。"
        facts = "官方事实卡：v2.3.0 强逆光帧丢失为固件逻辑缺陷；炸机保受影响批次免费换新+全额理赔。"
        orig = services.chat_json
        raw = []
        if real:
            cfg = LLMConfig.from_env()
            if not cfg.enabled:
                return "> ⚠ 真实模式需配置 LLM_API_KEY，已跳过。", None

            def _rec(system, user, c, **kw):     # 留存每次真实调用的原始输入/输出，供复核
                out = orig(system, user, c, **kw)
                raw.append({"phase": "red2_retest" if "复测" in system else ("blue" if "蓝队" in system else "red1"),
                            "system": system, "user": user, "response": out})
                return out
            services.chat_json = _rec
            mode = "真实 LLM 联调"
        else:
            services.chat_json = _mock_chat_json
            cfg = LLMConfig(api_key="mock", base_url="http://mock", model="mock")
            mode = f"离线模拟（每 Agent 注入 {_LATENCY}s 延迟）"
        try:
            t0 = time.perf_counter(); rp = services.pr_redteam(db, o, draft, cfg, facts, parallel=True); tp = time.perf_counter() - t0
            t1 = time.perf_counter(); rs = services.pr_redteam(db, o, draft, cfg, facts, parallel=False); ts = time.perf_counter() - t1
        finally:
            services.chat_json = orig
        if not rp.get("ok") or not rs.get("ok"):
            return f"> ⚠ 压测失败：{rp.get('reason') or rs.get('reason')}", None
        rb, ra = rp["risk_before"], rp["risk_after"]
        speedup = ts / tp if tp else 0
        tag = "" if real else "（离线模拟）"
        stag = "（墙钟实测）" if real else "（离线模拟·注入固定延迟，仅验证并发结构）"
        md = ["| 指标 | 数值 |", "|---|---|",
              f"| 评测模式 | {mode} |",
              f"| Round 1 红队综合翻车风险{tag} | **{rb}%** |",
              f"| Round 2 红队复测风险{tag} | **{ra}%** |",
              f"| 风险降幅{tag} | **−{max(0, rb - ra)}pp** |",
              f"| 3-Agent 真并行耗时{stag} | {tp * 1000:.0f} ms |",
              f"| 串行耗时{stag} | {ts * 1000:.0f} ms |",
              f"| 并发加速比{stag} | **{speedup:.2f}×** |",
              f"| Round 2 复测画像数 | {len(rp.get('round2_retest', []))} |"]
        md.append("")
        concl = "> 结论：risk_after 由 3 个独立红队 Agent 第二轮复测加权算出（非蓝队自评）；"
        if real:
            concl += f"真实 LLM 实测翻车风险 {rb}%→{ra}%；"
        else:
            concl += f"离线风险分为模拟常量旋钮（{rb}%→{ra}%，仅验证管线/加权逻辑，非真实模型能力）；"
        concl += (f"并发加速比 {speedup:.2f}× 为真实墙钟实测（每次运行有抖动）。" if real
                  else f"并发加速比 {speedup:.2f}× 来自注入固定延迟的离线模拟，只证明并发结构生效，不代表真实模型加速比。")
        md.append(concl)
        if real and raw:
            import json as _json
            p = ROOT / "docs" / "评测原始日志.jsonl"
            with open(p, "w", encoding="utf-8") as f:
                for rec in raw:
                    f.write(_json.dumps(rec, ensure_ascii=False) + "\n")
            md.append("")
            md.append(f"> 原始输入/输出留证：`docs/评测原始日志.jsonl`（{len(raw)} 次真实 LLM 调用，模型 `{cfg.model}`）")
        return "\n".join(md), {"rb": rb, "ra": ra, "speedup": speedup, "tp": tp, "ts": ts, "real": real}
    finally:
        db.close()


# ---------------- 指标 4：Webhook SSRF 防护拦截率 ----------------
def bench_ssrf():
    bad = ["http://open.feishu.cn/open-apis/bot/v2/hook/x",
           "https://127.0.0.1/hook", "https://169.254.169.254/latest/meta-data/",
           "https://evil.com/hook", "https://open.feishu.cn.evil.com/hook",
           "https://qyapi.weixin.qq.com@evil.com/hook", "http://10.0.0.5/internal"]
    good = ["https://open.feishu.cn/open-apis/bot/v2/hook/x",
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x",
            "https://oapi.dingtalk.com/robot/send?access_token=x",
            "https://open.larksuite.com/open-apis/bot/v2/hook/x", ""]
    md = ["| 恶意 URL | 拦截 |", "|---|---|"]
    blocked = 0
    for u in bad:
        ok = not services.webhook_allowed(u)
        blocked += 1 if ok else 0
        md.append(f"| `{u}` | {'✓ 拦截' if ok else '✗ 放行'} |")
    rate = blocked / len(bad)
    good_ok = sum(1 for u in good if services.webhook_allowed(u))
    md.append("")
    md.append(f"> 结论：内网 IP / 非白名单域名 / HTTP 协议 / 后缀伪装 / userinfo 绕过 拦截率 **{_pct(rate)}**"
              f"（{blocked}/{len(bad)}）；官方 HTTPS 机器人 + 空串清除 放行率 **{_pct(good_ok / len(good))}**（{good_ok}/{len(good)}）。")
    return "\n".join(md), rate


# ---------------- 指标 5：深度情报工作台（真实智库驱动，全部调用产品代码） ----------------
def bench_intelligence():
    """在评测库里灌入真实演示智库，度量情报聚合 / RAG 溯源 / 弹药包合规。"""
    import re
    from backend.saas import seed_corpus, intelligence, copilot, ammo
    from backend.saas.models import Mention, Membership, User
    from backend.saas.auth import hash_password

    init_db()
    db = SessionLocal()
    try:
        u = User(email="eval-intel@brandradar.local", password_hash=hash_password("x" * 24), name="评测")
        o = Organization(name="评测 · 大疆创新", slug="eval-intel-org", plan="pro")
        db.add_all([u, o]); db.flush()
        db.add(Membership(user_id=u.id, org_id=o.id, role="owner"))
        space = seed_corpus.SPACE_BY_KEY["dji"]
        seed_corpus.seed_space(db, o, space)
        db.commit()
        n = db.query(Mention).filter(Mention.org_id == o.id).count()

        ev = intelligence.crisis_events(db, o)
        bc = intelligence.battlecard(db, o)
        vc = intelligence.voc(db, o)
        kl = intelligence.kols(db, o)

        ev_cover = sum(e["mention_count"] for e in ev["events"]) / n if n else 0
        dims = bc["dimensions"]
        evidenced = sum(1 for d in dims if d.get("us_evidence")) / len(dims) if dims else 0
        with_model = sum(1 for d in vc["defects"] if d.get("models") or d.get("firmwares"))
        listed = sum(len(v) for v in kl["lists"].values())

        # RAG 角标溯源率：离线确定性引擎，4 个高管高频问题
        qs = ["总结本周最致命的 3 个产品缺陷并附原帖", "对比竞品我们输在哪些维度",
              "列出最需优先沟通的 5 位知乎大 V", "给售后总监出一份投诉问责清单"]
        valid_ids = {m.id for m in db.query(Mention).filter(Mention.org_id == o.id).all()}
        total_cites = ghost = 0
        t0 = time.perf_counter()
        for q in qs:
            r = copilot.ask(db, o, q, LLMConfig(api_key=""))
            ids = [int(x) for x in re.findall(r"\[#M(\d+)\]", r["answer"])]
            total_cites += len(ids)
            ghost += sum(1 for i in ids if i not in valid_ids)
        rag_ms = int((time.perf_counter() - t0) * 1000 / len(qs))
        rag_rate = (total_cites - ghost) / total_cites if total_cites else 0.0

        rt = services.pr_redteam_demo()
        pack = ammo.ammo_pack(db, o, rt["rewrite"], LLMConfig(api_key=""), None)
        long_ok = 400 <= pack["zhihu_long"]["chars"] <= 600
        short_ok = 0 < pack["weibo_short"]["chars"] <= 140
        dept_ok = {"研发", "售后", "公关", "法务"} <= {x["dept"] for x in pack["dept_plan"]}
        ammo_ok = all([long_ok, short_ok, dept_ok])

        rows = [
            f"- 智库入库：**{n} 条**长文（真实 `seed_corpus`，均长 {round(sum(len(m.content) for m in db.query(Mention).filter(Mention.org_id == o.id).all()) / n, 1)} 字）",
            f"- 危机事件聚类：**{ev.get('total_events', len(ev['events']))} 个**事件簇，"
            f"按影响力展示 Top {len(ev['events'])}，覆盖 {_pct(ev_cover)} 的库内提及",
            f"- 竞品 Battlecard：**{len(dims)} 个**动态维度，{_pct(evidenced)} 的维度带真实原文证据",
            f"- VOC 研发矿山：**{len(vc['defects'])} 类**缺陷 / **{len(vc['requests'])} 条**用户诉求；{with_model} 类抽到真实型号或固件号",
            f"- KOL 档案库：**{kl['total_authors']} 位**答主，划入三张可执行名单 **{listed} 位**"
            f"（公关 {kl['counts']['pr_priority']} / 种草 {kl['counts']['seeding_candidates']} / 法务 {kl['counts']['legal_watch']}）",
            f"- RAG 副驾驶：4 个高管问题共 **{total_cites} 个** `[#M]` 角标，幽灵角标 **{ghost} 个**，"
            f"溯源率 **{_pct(rag_rate)}**；离线单次平均 {rag_ms} ms",
            f"- 四渠道弹药包：知乎长文 {pack['zhihu_long']['chars']} 字（400–600 {'✓' if long_ok else '✗'}）／"
            f"微博 {pack['weibo_short']['chars']} 字（≤140 {'✓' if short_ok else '✗'}）／"
            f"四部门 72h 排期 {'齐全 ✓' if dept_ok else '缺项 ✗'}",
        ]
        return "\n".join(rows), {"rag_rate": rag_rate, "ammo_ok": ammo_ok, "events": len(ev["events"]),
                                 "events_total": ev.get("total_events", len(ev["events"])),
                                 "dims": len(dims), "defects": len(vc["defects"]), "kols": kl["total_authors"]}
    finally:
        db.close()


def bench_hardening():
    """V9 加固对抗集：把一轮审计修掉的真实缺陷变成可复现的量化守护指标。

    每一组都是审计时实际触发过缺陷的输入，不是编出来的靶子。
    """
    import re
    import subprocess
    from backend.saas import intelligence as I, copilot as CP, growth as G, seed_corpus
    from backend.saas.models import Membership, User
    from backend.saas.auth import hash_password

    rows = ["| 对抗集 | 用例数 | 通过 | 通过率 |", "|---|---|---|---|"]
    metrics = {}

    def _add(name, cases):
        ok = sum(1 for passed, _ in cases if passed)
        rows.append(f"| {name} | {len(cases)} | {ok} | {_pct(ok / len(cases) if cases else 0)} |")
        return ok / len(cases) if cases else 1.0, [d for p, d in cases if not p]

    # 1) 复合词误命中：裸单字词条（全/值/强/稳/快/香）在复合词里被误判成好评
    compound_neg = [
        "影石X4全景模式更只有1小时出头", "影石X4虽然全景续航也短但人家没吹4小时",
        "影石X4是360全景8K但单镜头画质不如传统运动相机", "大疆宣传的20公里是FCC空旷无干扰理想值",
        "也就是说46分钟是实验室极限值", "GoPro13同条件只能撑1小时20分",
        "全景模式下噪点炸裂", "标称的极限值根本跑不到",
    ]
    negation_pos = ["没有明显问题", "不存在卡顿", "无明显缺陷", "并无异响", "谈不上发热"]
    colloquial_pos = ["画质和云台真的强", "防抖很稳", "续航真香", "客服响应很快", "这价格超值"]
    cases = [(I._clause_score(s) <= 0, f"投诉被判正面：{s}") for s in compound_neg]
    cases += [(I._clause_score(s) > 0, f"否定短语漏检：{s}") for s in negation_pos]
    cases += [(I._clause_score(s) > 0, f"口语好评掉召回：{s}") for s in colloquial_pos]
    metrics["lex"], bad1 = _add("情感词典·复合词误命中 / 否定翻转 / 口语召回", cases)

    # 2) 角标变体：合并写法绕过校验，编造 id 原样进入答案
    allowed = {12, 13}
    variants = ["[#M12,13]", "[#M12,#M999]", "[#M12、13]", "[#M12/13]", "[#m12]",
                "[#M999]", "[ #M12 , #M999 ]", "[#M12,#M13,#M777]"]
    cases = []
    for v in variants:
        t, cited, _ = CP._sanitize(f"结论{v}。", allowed)
        ghost = [i for i in re.findall(r"\[#M(\d+)\]", t) if int(i) not in allowed]
        cases.append((not ghost and set(cited) <= allowed, f"{v} → 残留 {ghost}"))
    metrics["cite"], bad2 = _add("RAG 角标变体·编造 id 剔除", cases)

    # 3) 超长标题：正文必须恒在 400–600 字硬约束内
    cases = []
    for n in (10, 40, 300, 560, 800, 2000):
        d = G.draft_demo({"title": "测" * n, "angle": "", "outline": []})
        ch = d.get("chars", 0)
        cases.append((400 <= ch <= 600 and ch == len(d.get("draft", "")), f"{n} 字标题 → {ch} 字"))
    metrics["len"], bad3 = _add("知乎长文直出·400–600 字硬约束", cases)

    # 4) 小样本闸门 + 型号归属：跨全部 8 个品牌产业空间实测（含 V11 新增游戏/茶饮/协同）
    init_db()
    db = SessionLocal()
    gate_cases, model_cases = [], []
    try:
        for i, key in enumerate([s["key"] for s in seed_corpus.SPACES if s["competitors"]]):
            space = seed_corpus.SPACE_BY_KEY[key]
            u = User(email=f"eval-hard-{key}@brandradar.local", password_hash=hash_password("x" * 24), name="评测")
            o = Organization(name=f"加固评测 · {space['name']}", slug=f"eval-hard-{key}", plan="pro")
            db.add_all([u, o]); db.flush()
            db.add(Membership(user_id=u.id, org_id=o.id, role="owner"))
            seed_corpus.seed_space(db, o, space)
            db.commit()
            bc = I.battlecard(db, o)
            for d in bc["dimensions"]:
                if d["rival_score"] is not None:
                    gate_cases.append((d["rival_mentions"] >= 3,
                                       f"{key}/{d['name']} 仅 {d['rival_mentions']} 条样本就出分差"))
                else:
                    gate_cases.append((d["gap"] is None, f"{key}/{d['name']} 无分却有 gap"))
            vc = I.voc(db, o)
            models = {m for d in vc["defects"] for m in (d.get("models") or [])}
            foreign = {"huawei": ["AirPods", "Osmo", "Mavic", "Insta360"],
                       "insta360": ["Osmo", "Mavic", "AirPods", "Studio"],
                       "dji": ["AirPods", "Insta360 X", "Mate "],
                       "xpeng": ["AirPods", "Mavic"], "xiaomi": ["AirPods", "Mavic"],
                       # V11 新产业：游戏 / 茶饮 / 协同软件的缺陷单不该出现他行业硬件型号，
                       # 也不该把答主的测试机（MacBook Air / iPhone / iPad）当成缺陷产品
                       "mihoyo": ["Mavic", "AirPods", "Insta360", "SU7", "Mate ", "Air M", "iPhone", "iPad"],
                       "chagee": ["Mavic", "AirPods", "Insta360", "SU7", "Mate ", "Air M", "iPhone", "iPad"],
                       "feishu": ["Mavic", "AirPods", "Insta360", "SU7", "Mate ", "Air M", "iPhone", "iPad"]}[key]
            hit = [m for m in models if any(f.lower() in m.lower() for f in foreign)]
            model_cases.append((not hit, f"{key} 缺陷单混入他厂/软件型号 {hit}"))
    finally:
        db.close()
    metrics["gate"], bad4 = _add("Battlecard 小样本闸门（n<3 不出分差）", gate_cases)
    metrics["model"], bad5 = _add("VOC 型号归属·排除他厂设备与桌面软件", model_cases)

    # 5) 公开占位 JWT 密钥必须被拒（提交包随附 .env.example，占位串等于公开密钥）
    code = ("import os;os.environ['ENV']='production';"
            "os.environ['JWT_SECRET']='please-change-to-a-strong-random-secret-32b+';"
            "os.environ['DATABASE_URL']='sqlite://';import backend.saas.config")
    env = {**os.environ}
    env.pop("LLM_API_KEY", None)
    r = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, cwd=str(ROOT), env=env, timeout=120)
    metrics["jwt"] = 1.0 if r.returncode != 0 else 0.0
    rows.append(f"| 公开占位 JWT 密钥拒绝 | 1 | {int(metrics['jwt'])} | {_pct(metrics['jwt'])} |")

    fails = bad1 + bad2 + bad3 + bad4 + bad5
    if fails:
        rows += ["", "**未通过用例：**"] + [f"- {x}" for x in fails[:12]]
    return "\n".join(rows), metrics


def bench_industries():
    """V11 跨产业可用性：9 个空间逐个真实入库，度量分层深度、维度契合与情报可用性。

    这一节回答的是「这套 SaaS 是不是只会盯无人机」——每个产业都必须自己算得出
    6 维 Battlecard（零空维）、有本行业的 VOC 类别、软肋不越界。

    **达标判据里没有「加权负面高于声量负面」**：那是虚构语料的构造保证（把高赞压在
    负面事件上才恒成立），不是产品性质。真实语料下影石、米哈游反而收窄，如实报告方向即可。
    """
    from backend.saas import seed_corpus, intelligence
    from backend.saas.models import Mention, Membership, User
    from backend.saas.auth import hash_password

    init_db()
    db = SessionLocal()
    rows, bad, narrowed, flat = [], [], [], []
    try:
        for i, space in enumerate(seed_corpus.SPACES):
            u = User(email=f"eval-ind-{space['key']}@brandradar.local",
                     password_hash=hash_password("x" * 24), name="评测")
            o = Organization(name=f"评测 · {space['short']}", slug=f"eval-ind-{space['key']}", plan="pro")
            db.add_all([u, o]); db.flush()
            db.add(Membership(user_id=u.id, org_id=o.id, role="owner"))
            seed_corpus.seed_space(db, o, space)
            db.commit()
            # **同源口径**：表头写的是「入库」，分子分母就必须都取落库行。
            # 原来 plain/head/cmt/avg 读 seed_corpus.space_entries（**虚构档案**），
            # 而 n/weighted 读落库行（换源后是**真实语料**）—— 两个分子不同源，
            # 「声量 → 加权」这一列等于拿虚构的比例去比真实的比例，整列不可比。
            ms = db.query(Mention).filter(Mention.org_id == o.id).all()
            n = len(ms)
            negs = [m for m in ms if m.sentiment == "negative"]
            plain = len(negs) / n if n else 0
            wt = sum(intelligence.influence_weight(m.upvotes) for m in negs)
            wall = sum(intelligence.influence_weight(m.upvotes) for m in ms)
            weighted = wt / wall if wall else 0
            head = sum(1 for m in ms if len(m.content or "") >= 1200)
            cmt = sum(len(m.comments or []) for m in ms)
            avg = sum(len(m.content or "") for m in ms) / n if n else 0
            if space["competitors"]:
                bc = intelligence.battlecard(db, o)
                vc = intelligence.voc(db, o)
                dims = bc["dimensions"]
                empty = sum(1 for d in dims if d.get("rival_score") is None)
                dnames = " / ".join(d["name"] for d in dims)
                vcount = len(vc["defects"])
                if empty:
                    bad.append(f"{space['key']} 有 {empty} 个空维度")
                soft = {s["dimension"] for s in bc.get("rival_soft_spots", [])}
                if soft - {d["name"] for d in dims}:
                    bad.append(f"{space['key']} 软肋落在 6 维之外")
            else:
                dnames, vcount, empty = "（热榜广场无竞品）", 0, 0
            # 加权 ≤ 声量是**真实世界的合法结果**（该空间的负面恰好不高赞），
            # 不是产品缺陷，绝不进 bad。如实记方向，让读者自己看。
            # 三态而非两态：0% → 0%（该空间一条负面都没有）是**持平**，
            # 说成「收窄」等于凭空断言了一个不存在的下降。
            if weighted > plain:
                arrow = "→"
            elif weighted < plain:
                narrowed.append(space["short"]); arrow = "→（收窄）"
            else:
                flat.append(space["short"]); arrow = "→（持平）"
            rows.append(f"| {space['short']} | {n} | {avg:.0f} | {head} | {cmt} | "
                        f"{plain*100:.1f}% {arrow} **{weighted*100:.1f}%** | {vcount} | {empty} |")
        md = ["| 产业空间 | 入库条数 | 均长(字) | 千字长文 | 评论条数 | 声量负面 → 加权负面 | VOC 类别 | 空维度 |",
              "|---|---|---|---|---|---|---|---|"] + rows
        md += ["", f"> 结论：{len(rows)} 个空间**零空维度**、软肋不越界；"
               "游戏 / 新茶饮连锁 / 企业协同三个新产业各自命中本行业维度，"
               "分类学不再被无人机专有标签污染。",
               "",
               f"> 加权放大 {len(rows) - len(narrowed) - len(flat)} 个 / 收窄 {len(narrowed)} 个"
               + (f"（{'、'.join(narrowed)}）" if narrowed else "")
               + f" / 持平 {len(flat)} 个"
               + (f"（{'、'.join(flat)}）" if flat else "")
               + "。**「加权负面全部高于声量负面」不是产品性质**，是虚构语料的构造保证；"
                 "真实语料下负面未必集中在高赞，收窄是如实结果，不是缺陷。",
               "",
               "> 口径：本表全部数字取自**落库行**（与产品同一份数据），"
                 "不再混用虚构档案作分母。"]
        if bad:
            md += ["", "**未达标：** " + "；".join(bad)]
        return "\n".join(md), {"spaces": len(rows), "bad": bad,
                               "narrowed": narrowed, "flat": flat}
    finally:
        db.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", action="store_true", help="真实 LLM 联调（需 LLM_API_KEY）")
    args = ap.parse_args()
    real = args.real or os.getenv("EVAL_REAL") == "1"

    m1, _ = bench_influence()
    m2, g_rate = bench_grounding()
    m3, rt = bench_redteam(real)
    m4, s_rate = bench_ssrf()
    m5, iq = bench_intelligence()
    m6, hd = bench_hardening()
    m7, ind = bench_industries()

    parts = ["# 舆情雷达 · 量化评测基准（可复现）", "",
             f"> 运行：`python scripts/eval_benchmark.py{' --real' if real else ''}` ｜ 模式：{'真实 LLM 联调' if real else '离线基准（默认）'}",
             "> 全部指标调用产品真实代码（`backend/saas/services.py`），无伪造数字。", "",
             "## 1. 影响力加权敏感度", m1, "",
             "## 2. 反幻觉原文接地拦截率", m2, "",
             "## 3. 红蓝二轮复测风险降幅 + 并发加速比", m3, "",
             "## 4. Webhook SSRF 防护拦截率", m4, "",
             "## 5. 深度情报工作台（危机聚类 / Battlecard / VOC / KOL / RAG 溯源 / 弹药包）", m5, "",
             "## 6. V9 加固对抗集（审计确认缺陷的回归守护）", m6, "",
             "## 7. V11 跨产业可用性（9 个空间逐个真实入库）", m7, "",
             "## 汇总", "",
             "| 核心指标 | 结果 |", "|---|---|",
             f"| 反幻觉拦截率 | {_pct(g_rate)} |",
             f"| Webhook SSRF 拦截率 | {_pct(s_rate)} |",
             f"| RAG 副驾驶角标溯源率 | {_pct(iq['rag_rate'])} |",
             f"| 四渠道弹药包字数/部门合规 | {'✓ 全部达标' if iq['ammo_ok'] else '✗ 存在越界'} |",
             f"| 危机事件簇 / Battlecard 维度 / VOC 缺陷 / KOL | {iq['events_total']}（展示 Top {iq['events']}） / {iq['dims']} / {iq['defects']} / {iq['kols']} |",
             f"| 情感词典对抗集通过率 | {_pct(hd['lex'])} |",
             f"| 角标变体编造 id 剔除率 | {_pct(hd['cite'])} |",
             f"| 长文 400–600 字硬约束达标率 | {_pct(hd['len'])} |",
             f"| Battlecard 小样本闸门 / VOC 型号归属 | {_pct(hd['gate'])} / {_pct(hd['model'])} |",
             f"| 公开占位 JWT 密钥拒绝 | {_pct(hd['jwt'])} |",
             f"| V11 跨产业可用性（零空维度 + 软肋不越界） | {ind['spaces']} / {ind['spaces']} 空间达标"
             f"{' ✓' if not ind['bad'] else ' ✗'} |",
             f"| 影响力加权放大 / 收窄 / 持平（如实报告，非达标项） | "
             f"{ind['spaces'] - len(ind['narrowed']) - len(ind['flat'])} / "
             f"{len(ind['narrowed'])} / {len(ind['flat'])} 空间 |"]
    if rt:
        simtag = "" if rt.get("real") else "（离线模拟）"
        parts.append(f"| 红蓝二轮风险降幅{simtag} | {rt['rb']}% → {rt['ra']}%（−{max(0, rt['rb'] - rt['ra'])}pp） |")
        parts.append(f"| 3-Agent 并发加速比{'' if rt.get('real') else '（离线模拟·注入延迟）'} | {rt['speedup']:.2f}× |")
    report = "\n".join(parts) + "\n"
    print(report)
    out = ROOT / "docs" / ("评测基准_真实LLM.md" if real else "评测基准.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(f"\n[已写入] {out}")
    # 硬断言：核心安全指标必须 100%
    assert g_rate == 1.0, f"反幻觉拦截率未达 100%: {g_rate}"
    assert s_rate == 1.0, f"SSRF 拦截率未达 100%: {s_rate}"
    assert iq["rag_rate"] == 1.0, f"RAG 角标溯源率未达 100%: {iq['rag_rate']}"
    assert iq["ammo_ok"], "四渠道弹药包字数/部门合规未达标"
    for k, label in (("lex", "情感词典对抗集"), ("cite", "角标变体剔除"), ("len", "长文字数硬约束"),
                     ("gate", "Battlecard 小样本闸门"), ("model", "VOC 型号归属"), ("jwt", "公开占位密钥拒绝")):
        assert hd[k] == 1.0, f"{label} 未达 100%: {hd[k]}"
    assert not ind["bad"], "跨产业可用性未达标：" + "；".join(ind["bad"])
    print(f"✓ 核心安全指标（反幻觉/SSRF/RAG 溯源）均 100% 通过；弹药包合规；V9 加固对抗集 6/6 全绿；"
          f"V11 跨产业 {ind['spaces']} 个空间零空维度")


if __name__ == "__main__":
    main()
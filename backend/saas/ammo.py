"""红蓝对抗作战室 2.0 后端增强：Round 3 定向补刀 / 四渠道公关弹药包 / 压测历史存档。

铁律：所有统计与证据均从本组织真实 mentions 动态计算（多租户隔离 org_id）；
无 LLM 时走确定性推导并明确标注 demo，绝不冒充红队真实打分；无数据如实留空。
只 import services，不修改它；services 不会反向 import 本模块，无循环导入。
"""
from __future__ import annotations

import datetime as dt
import json
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from ..llm import LLMConfig, LLMError, chat_json
from .models import Organization, Monitor, Mention, RedTeamRun
from . import services


def _vt(n):
    """赞同展示口径：缺失 → 「未返回」，0 如实显示 0（绝不把缺失渲染成 0 赞）。"""
    from .quality import votes_text
    return votes_text(n)


# ---------------- 通用小工具 ----------------
def _clamp(v) -> int:
    return services._clamp_score(v)


def _plan_dates() -> dict:
    """承诺时间点：以当前时刻（北京时间口径）为基准的相对排期。
    这是「计划口径」而非数据断言：d1=24h 内自查入口，d2=72h 内修复推送。"""
    now = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=8)
    d1 = now + dt.timedelta(days=1)
    d2 = now + dt.timedelta(days=3)
    return {"d1": f"{d1.month}月{d1.day}日", "d2": f"{d2.month}月{d2.day}日"}


def _org_brand(db: Session, org: Organization) -> str:
    mon = db.execute(select(Monitor).where(Monitor.org_id == org.id).order_by(Monitor.id)).scalars().first()
    return ((mon.brand if mon and mon.brand else org.name) or "").strip()


def _device_terms(brand: str) -> tuple:
    """按产业选择设备标识与日志口径，避免跨行业套话（车=车架号/行车日志）。"""
    b = brand or ""
    if any(k in b for k in ("小鹏", "小米", "汽车", "蔚来", "理想")):
        return "车架号", "行车日志"
    if any(k in b for k in ("大疆", "无人机", "航拍")):
        return "序列号", "飞行日志"
    return "序列号", "设备日志"


# ---------------- 真实要素抽取（型号/版本/诉求词，自己实现，不 import intelligence） ----------------
_MODEL_PATTERNS = [
    r"(?<![A-Za-z0-9])(?:Mavic|Air|Mini|Avata|Neo|Flip|Inspire)\s*\d+(?:\s*(?:Pro|Classic|SE|Cine))?",
    r"(?<![A-Za-z0-9])(?:SU7|YU7|G6|G9|P7i?|X9|P5|MONA\s*M03)(?:\s*(?:Ultra|Max|Pro|Plus))?(?![0-9])",
    r"(?<![A-Za-z0-9])(?:Mate|Pura|nova|Pocket)\s*\d+(?:\s*(?:Pro|Ultra|RS))?",
    r"(?<![A-Za-z0-9])(?:X5|X4|X3|Ace\s*Pro\s*2?|GO\s*3S?|One\s*(?:RS|X2?))(?![0-9])",
    r"(?<![A-Za-z0-9])ADS\s*\d+(?:\.\d+)?",
    r"(?<![A-Za-z0-9])[A-Z][A-Za-z]{0,9}\s?\d{1,4}(?:\s?(?:Pro|Max|Ultra|Plus|SE|Classic))?(?:\s*版)?",
]
_MODEL_BLACKLIST = {"O4", "H5"}          # 图传协议/网页壳，不是产品型号
_VERSION_RE = re.compile(r"[vV]\d+(?:\.\d+){1,3}")
_OS_RE = re.compile(r"(?:鸿蒙|HarmonyOS|澎湃OS|HyperOS)\s*\d+(?:\.\d+){1,2}")
_DEMAND_WORDS = ["退款", "退定金", "理赔", "赔偿", "赔付", "换新", "召回", "举证", "维修",
                 "交付", "道歉", "补偿", "免费", "折旧", "格式条款", "律师函", "集体投诉", "维权"]


def _extract_model(text: str) -> Optional[str]:
    t = text or ""
    for pat in _MODEL_PATTERNS:
        for m in re.finditer(pat, t):
            cand = m.group(0).strip()
            if cand in _MODEL_BLACKLIST:
                continue
            if re.match(r"\.\d", t[m.end():]):    # 版本号片段（V12.5.4 的 V12）不算型号
                continue
            return cand
    return None


def _extract_version(text: str) -> Optional[str]:
    t = text or ""
    m = _VERSION_RE.search(t) or _OS_RE.search(t)
    return m.group(0) if m else None


def _bump_version(ver: str) -> str:
    """计划修复版本号：末段 +1（四位末段按厂商惯例 +100），仅作承诺口径。"""
    parts = ver.split(".")
    last = parts[-1]
    if last.isdigit():
        n = int(last) + (100 if len(last) >= 4 else 1)
        parts[-1] = str(n).zfill(len(last))
    return ".".join(parts)


def _verbatim_quote(text: str) -> str:
    """逐字原文前缀切片（保证接地），按子句边界收口，最长 56 字。"""
    t = (text or "").strip()
    if not t:
        return ""
    seg = t[:56]
    k = max(seg.rfind("。"), seg.rfind("，"), seg.rfind("；"), seg.rfind("！"), seg.rfind("？"))
    if k >= 16:
        seg = seg[:k]
    return seg.strip()


def _short_label(t: str, width: int = 30) -> str:
    """事件短名：截断必须落在句读上，绝不出现「…涉及财」这种半截词。"""
    s = (t or "").strip()
    if len(s) <= width:
        return s
    head = s[:width]
    stops = [j for j, ch in enumerate(head) if ch in "，。；、：,;"]
    if stops and stops[-1] >= width // 2:
        return head[:stops[-1]]
    return head.rstrip("的了和与及") + "…"


def _facts(db: Session, org: Organization) -> dict:
    """从本组织真实 mentions 抽取公关所需要素：最高赞负面事件/型号/固件/诉求/统计。
    无负面数据时 has_data=False，各证据字段如实留空，绝不编造。"""
    brand = _org_brand(db, org)
    ms = db.execute(select(Mention).where(Mention.org_id == org.id)).scalars().all()
    negs = sorted([m for m in ms if m.sentiment == "negative" and not m.is_competitor],
                  key=lambda m: -(m.upvotes or 0))
    device_id, log_term = _device_terms(brand)
    f = {"brand": brand, "model": None, "version": None, "next_version": None,
         "event_key": "", "event_label": "", "neg_count": 0, "event_upvotes": 0,
         "top_upvotes": 0, "quote": "", "demands": [], "topics": [], "top_title": "",
         "device_id": device_id, "log_term": log_term, "has_data": bool(negs),
         "ammo": [], **_plan_dates()}
    if not negs:
        return f
    top = negs[0]
    ek = top.event_key or ""
    same = [m for m in negs if ek and m.event_key == ek] or negs
    corpus = "\n".join((m.title or "") + "\n" + (m.content or "") for m in negs[:8])
    ver = _extract_version(top.content or "") or _extract_version(corpus)
    demands_text = "\n".join((m.content or "") for m in negs[:3])
    f.update({
        "event_key": ek,
        "event_label": _short_label(top.risk_reason or top.title or "集中负面反馈"),
        "neg_count": len(same),
        "event_upvotes": sum(int(m.upvotes or 0) for m in same),
        "top_upvotes": int(top.upvotes or 0), "top_upvotes_text": _vt(top.upvotes),
        "votes_missing": sum(1 for m in same if m.upvotes is None),
        "quote": _verbatim_quote(top.content or top.title or ""),
        "demands": [w for w in _DEMAND_WORDS if w in demands_text][:5],
        "topics": [t for t in (top.topics or []) if isinstance(t, str)][:3],
        "top_title": (top.title or "")[:60],
        "model": _extract_model((top.title or "") + "\n" + (top.content or "")) or _extract_model(corpus),
        "version": ver,
        "next_version": _bump_version(ver) if ver else None,
        "ammo": [{"text": (m.content or "")[:220], "upvotes": int(m.upvotes or 0)} for m in negs[:3]],
    })
    return f


# ---------------- 字数硬约束工具（生成后校验，不达标补齐/截断） ----------------
def _fit_range(t: str, lo: int, hi: int, extras: list, fallback: str = "") -> str:
    """把文本约束到 [lo, hi] 字：超长先按句子边界截断，不足再逐句补 concrete 承诺句。
    若补句池耗尽仍不足 lo（如 LLM 只吐了几个字），整段回退到达标的 fallback，绝不注水。"""
    t = (t or "").strip()
    if len(t) > hi:
        seg = t[:hi]
        k = max(seg.rfind("。"), seg.rfind("！"), seg.rfind("？"))
        t = seg[:k + 1] if k >= lo - 1 else seg[:hi - 1].rstrip("，、；：") + "。"
    for s in extras:
        if len(t) >= lo:
            break
        if t and not t.endswith(("。", "！", "？")):
            t += "。"
        if len(t) + len(s) <= hi:
            t += s
        else:
            room = hi - len(t)
            if room >= 24:
                piece = s[:room - 1]
                k = piece.rfind("，")
                if k >= 12:
                    piece = piece[:k]
                t += piece + "。"
            break
    if len(t) < lo:                       # 极端兜底：补一句可核查承诺（仍受 hi 约束）
        tail = "以上承诺逐项可核查，进度每日公示，接受第三方复测与用户监督，跳票按补偿标准翻倍执行。"
        if len(t) + len(tail) <= hi:
            t += tail
    if len(t) < lo and fallback:          # 仍不足 → 整段替换为达标确定性文本（非注水）
        t = fallback
    return t


def _fit_max(t: str, hi: int) -> str:
    """上限约束：超长按子句边界截断，保证结果 ≤ hi 字。"""
    t = (t or "").strip()
    if len(t) <= hi:
        return t
    seg = t[:hi]
    k = max(seg.rfind("。"), seg.rfind("；"), seg.rfind("，"))
    seg = seg[:k] if k >= 40 else seg[:hi - 1]
    return seg.rstrip("，、；：") + "。"


def _pad_list(items, pool: list, hi: int) -> list:
    """去重合并：真实产出优先，不足用确定性骨架补齐，最多 hi 条。"""
    out = []
    for x in list(items or []) + list(pool):
        x = str(x).strip()
        if x and x not in out:
            out.append(x)
        if len(out) >= hi:
            break
    return out


# ---------------- 1) Round 3：对未服气红队画像定向补刀 ----------------
_R3_BLUE_SYS = """你是品牌公关蓝队。Round 2 复测中仍有红队画像未服气，现在只做定向补刀：
只针对列出的未服气点改写，已服气部分与既有硬核承诺必须原样保留，不得新增空话套话。
铁律：每个未服气点都要给出可核查的时间点/赔付口径/责任认领；只依据给定真实弹药，不编造。只输出 JSON：
{"rewrite":"定向加固后的终版声明 v3(120~260字)","fixes":["针对某画像的改动1","改动2"]}"""


def _harden_focus(persona: str) -> str:
    if "维权" in persona:
        return "赔付口径与可核查时间点"
    if "大 V" in persona or "理性" in persona:
        return "技术责任认领与日志口径"
    return "去套话的可验证动作"


def _harden_sentence(persona: str, comment: str, f: dict) -> str:
    """确定性定向加固句：按画像痛点补上时间点/赔付口径/责任认领（规则骨架，要素来自 DB）。"""
    dev, log = f["device_id"], f["log_term"]
    d1, d2 = f["d1"], f["d2"]
    nver = f"（计划版本 {f['next_version']}）" if f.get("next_version") else ""
    point = (comment or "上一轮未堵住的点").strip()[:40]
    if "维权" in persona:
        return (f"针对「{point}」补齐赔付口径：受影响用户无需自行举证，凭{dev}登记专项工单即可，"
                f"{d2} 18:00 前完成首批审核；确认属产品责任的按购机凭证全额赔付，"
                f"{d1} 起每日 18:00 公示处理进度，逾期未决按承诺标准加倍补偿。")
    if "大 V" in persona or "理性" in persona:
        return (f"针对「{point}」认领技术责任：确认该问题为产品软件/固件逻辑缺陷而非用户使用不当，"
                f"{d2} 18:00 前推送修复更新{nver}，同步公开复现条件、修复前后{log}对照与归因报告，接受第三方复测。")
    return (f"针对「{point}」删除全部「高度重视/深表歉意」类套话，改为可核查动作："
            f"{d1} 上线{dev}批次自查入口，{d2} 公布修复与赔付进度日报，"
            f"任何一项跳票，补偿标准自动翻倍并公开说明原因。")


def _det_retest(a: dict, persona: str) -> dict:
    """确定性保守复测：规则推导降 12 分、下限 8、≤15 判服气。明确标注非红队实测。"""
    base = a.get("risk_score")
    base = _clamp(base) if base is not None else 55
    score = max(8, base - 12)
    return {"persona": persona,
            "retest_comment": f"【确定性推导·非红队实测】已按规则补上{_harden_focus(persona)}，保守下调 12 分；"
                              f"该路红队复测未成功（未配置大模型或调用失败），真实服气与否需由该画像复测确认。",
            "risk_score": score, "resolved": score <= 15, "_ok": False}


def round3(db: Session, org: Organization, run: RedTeamRun, cfg: LLMConfig) -> dict:
    """对 Round 2 未服气画像精准补刀：定向改写 v3 → 真实回传这些画像复测。

    口径 honesty：
    - risk_after / risk_after_round3 只统计 comparable_personas（R2 有分的同一批画像），前后可比；
      含 R2 失败路的全量加权值另放 risk_after_round3_all，绝不混用两套分母。
    - round3_ok 要求每一路都真实复测成功且服气；任一路走确定性兜底则 demo=True、该路 grounded=False。
    副作用：写回 run.result_json.round3 并更新 run.risk_after，commit。
    """
    if run is None or run.org_id != org.id:
        return {"ok": False, "reason": "压测记录不存在或不属于当前组织"}
    res = dict(run.result_json or {})
    round2 = [a for a in (res.get("round2_retest") or []) if isinstance(a, dict)]
    if not round2:
        return {"ok": False, "reason": "该压测记录缺少 Round 2 复测数据，无法定向补刀"}
    targets = [a for a in round2 if not a.get("resolved")]
    if not targets:
        return {"ok": False, "reason": "Round 2 三路红队均已服气，无需补刀"}

    prev_r3 = res.get("round3") or {}
    risk_before = _clamp(res.get("risk_before", run.risk_before))
    ikey = res.get("intensity") or run.intensity or "normal"
    ic = services.intensity_conf(ikey)
    persona_w = {p[0]: p[1] for p in services._RED_PERSONAS}
    # Round 2 基线必须与 Round 3 用**同一份画像键集 + 同一套烈度权重**，否则前后对比是两套口径：
    # 权重对齐了但画像集合没对齐（R2 失败路被剔出基线、R3 又补回）会造出「风险 12% → 25%」的假回升。
    base_map = {a["persona"]: a["risk_score"] for a in round2
                if a.get("persona") and a.get("risk_score") is not None}
    w_of = lambda p: ic["weights"].get(p, persona_w.get(p, 1.0))  # noqa: E731
    r2_pairs = [(s, w_of(p)) for p, s in base_map.items()]
    risk_after_r2 = services._weighted_risk(r2_pairs) if r2_pairs else _clamp(
        prev_r3.get("risk_after_round2", res.get("risk_after", run.risk_after)))
    v2 = (res.get("rewrite") or run.draft or "").strip()
    persona_sys = {p[0]: p[2] for p in services._RED_PERSONAS}
    round1 = {a.get("persona"): a for a in (res.get("round1_red") or res.get("red_team") or []) if isinstance(a, dict)}
    target_names = [a.get("persona") or "未知画像" for a in targets]
    f = _facts(db, org)

    # ---- 蓝队定向改写（LLM 失败 → 整体降级确定性补刀） ----
    demo = False
    rewrite_v3, fixes = "", []
    if cfg is not None and getattr(cfg, "enabled", False):
        try:
            user = json.dumps({
                "终版v2": v2,
                "未服气画像": [{"persona": a.get("persona"), "retest_comment": a.get("retest_comment", ""),
                             "上一轮恶评": round1.get(a.get("persona"), {}).get("attack", "")} for a in targets],
                "品牌": f["brand"], "真实负面弹药": f["ammo"],
            }, ensure_ascii=False)
            blue = chat_json(_R3_BLUE_SYS + "\n" + ic["extra"], user, cfg)
            rewrite_v3 = (blue.get("rewrite") or "").strip()
            fixes = [str(x).strip() for x in (blue.get("fixes") or []) if str(x).strip()]
            if not rewrite_v3:
                raise LLMError("蓝队未产出 v3 终版")
        except LLMError:
            rewrite_v3 = ""
    if not rewrite_v3:
        demo = True
        harden = []
        for a in targets:
            p = a.get("persona") or ""
            comment = (a.get("retest_comment") or "").strip() \
                or (round1.get(p, {}).get("fact_gap") or round1.get(p, {}).get("attack") or "")
            s = _harden_sentence(p, comment, f)
            harden.append(s)
            fixes.append(f"定向加固·{p}：{s}")
        rewrite_v3 = (v2 + "\n" + "\n".join(harden)).strip() if v2 else "\n".join(harden)

    # ---- 复测：有 LLM 真回传未服气画像并发复测；单路失败该路降级确定性 ----
    def _llm_retest(a):
        p = a.get("persona") or ""
        sys = persona_sys.get(p)
        if not sys:
            return None
        try:
            r = chat_json(services._retest_sys(p, sys) + "\n" + ic["extra"],
                          f"品牌定向加固终版 v3：{rewrite_v3}\n你上一轮复测短评：{a.get('retest_comment', '')}\n"
                          f"你上一轮恶评：{round1.get(p, {}).get('attack', '')}\n请复测 v3 是否堵住了你指出的点。", cfg)
            return {"persona": p, "retest_comment": str(r.get("retest_comment") or ""),
                    "risk_score": _clamp(r.get("risk_score")), "resolved": bool(r.get("resolved")), "_ok": True}
        except LLMError:
            return None

    if demo:
        retest = [_det_retest(a, a.get("persona") or "") for a in targets]
    else:
        with ThreadPoolExecutor(max_workers=3) as ex:
            llm_results = list(ex.map(_llm_retest, targets))
        retest = [r if r is not None else _det_retest(a, a.get("persona") or "")
                  for a, r in zip(targets, llm_results)]

    # ---- 风险分：目标画像用 Round 3 新分，已服气画像保留 Round 2 分，按烈度权重加权 ----
    score_map = {a.get("persona"): a.get("risk_score") for a in round2 if a.get("persona")}
    for r in retest:
        score_map[r["persona"]] = r["risk_score"]
    # 对外头条口径：只遍历 base_map 的键，保证 R2 基线与 R3 终值是同一批画像
    pairs = [(score_map.get(p), w_of(p)) for p in base_map]
    valid = [(s, w) for s, w in pairs if s is not None]
    r3 = services._weighted_risk(valid) if valid else risk_after_r2
    # 全量口径（含 R2 失败、R3 才补上分的画像）另开字段，不与上面的可比口径混用
    all_pairs = [(s, w_of(p)) for p, s in score_map.items() if s is not None]
    r3_all = services._weighted_risk(all_pairs) if all_pairs else r3
    # 每一路都必须是「真实红队复测成功(_ok) 且服气(resolved)」才算通过；确定性兜底不算
    round3_ok = bool(retest) and all(r["resolved"] and r.get("_ok") for r in retest)
    # 任一路走确定性兜底 → 整轮标 demo，前端 ⚠ 横幅据此出现，绝不冒充红队实测
    demo = demo or not all(r.get("_ok") for r in retest)
    pub_retest = [{**{k: r[k] for k in ("persona", "retest_comment", "risk_score", "resolved")},
                   "grounded": bool(r.get("_ok")), "_ok": bool(r.get("_ok"))} for r in retest]

    # ---- 副作用：写回存档（顶层 rewrite/risk_after 指向最新终版，round3 子档保留 delta） ----
    res["round3"] = {"targets": target_names, "fixes": fixes, "rewrite": rewrite_v3,
                     "retest": pub_retest, "risk_after_round2": risk_after_r2,
                     "risk_after_round3": r3, "risk_after_round3_all": r3_all,
                     "comparable_personas": list(base_map),
                     "round3_ok": round3_ok, "demo": demo, "intensity": ikey}
    res["rewrite"] = rewrite_v3
    res["risk_after"] = r3
    run.result_json = res                 # 重新赋值触发 JSON 列变更检测
    run.risk_after = r3
    db.commit()
    return {"ok": True, "demo": demo, "round3_targets": target_names, "round3_fixes": fixes,
            "rewrite": rewrite_v3, "round3_retest": pub_retest,
            "risk_before": risk_before, "risk_after": risk_after_r2,
            "risk_after_round3": r3, "risk_after_round3_all": r3_all,
            "comparable_personas": list(base_map), "round3_ok": round3_ok, "run_id": run.id}


# ---------------- 2) 四渠道公关实战弹药包 ----------------
_AMMO_SYS = """你是企业公关实战弹药工厂。基于已通过红蓝对抗压测的终版声明与真实舆情要素，产出四渠道弹药包。
铁律：只使用给定事实与数字，不编造型号/版本/数据；不硬广、不甩锅、不空话；承诺必须可核查。只输出 JSON：
{"zhihu_long":{"title":"知乎专业技术复盘标题","body":"400~600字长文：先结论→技术归因→实测/日志口径→补偿与时间表→自查入口"},
 "weibo_short":{"body":"不超过140字的微博/小红书速报，含关键承诺与时间点"},
 "cs_sop":{"opening":"一线客服1V1开场安抚话术","steps":["4~6步处置流程"],"forbidden":["3~5条禁语"],
           "escalation":"升级条件与去向","script":"一段完整可照读话术"},
 "dept_plan":[{"dept":"研发|售后|公关|法务","window":"0-6h|6-24h|24-48h|48-72h",
               "owner":"负责人","actions":["具体动作"],"deliverable":"交付物"}]四部门齐全，覆盖72小时}"""

_DEPTS = ("研发", "售后", "公关", "法务")
_WINDOWS = ("0-6h", "6-24h", "24-48h", "48-72h")


def _zhihu_extras(f: dict) -> list:
    """补齐用的 concrete 承诺句池（非注水：每句都是可执行动作）。"""
    dev, log = f["device_id"], f["log_term"]
    return [
        f"受影响用户可凭{dev}在官方服务页专项通道自查批次，查询结果与处理进度实时同步。",
        f"我们向受影响用户开放原始{log}查询，复现条件与修复前后数据对照一并公开。",
        "专项客服一对一登记，材料缺失不影响工单受理，审核时限 3 个工作日。",
        "处理进度每日 18:00 公示，赔付到账名单脱敏公开，接受用户核对。",
        "我们邀请第三方检测机构复测修复效果，复测报告全文公开。",
        "对因本次问题产生直接损失的用户，凭购机凭证与损失清单逐项核算补偿。",
        "任一承诺跳票，补偿标准自动翻倍，并在官方渠道公开说明原因。",
        "媒体与监管问询由专项专班统一答复，口径与本文一致，不另设私下解释。",
        "老用户关怀通道同步开启，受影响批次延保与免费检测一并安排。",
        "受影响批次用户可享免费检测与延保，检测往返运费由我们承担。",
        "我们设立专项赔付准备金，确保赔付不因内部流程审批而延迟。",
        "每一次进度更新都附时间戳与责任人，用户可追溯、可质询。",
        "本复盘随处理进度持续更新，直至每一位受影响用户的问题闭环。",
    ]


def _det_pack(stmt: str, f: dict) -> dict:
    """确定性高质量生成：真实要素（型号/固件/诉求/统计/逐字原话）填充结构化模板。"""
    brand = f["brand"] or "我们"
    ev = f["event_label"] or "近期集中反馈"
    ev_short = ev[:14]
    dev, log = f["device_id"], f["log_term"]
    d1, d2 = f["d1"], f["d2"]
    model, ver, nver = f["model"], f["version"], f["next_version"]
    ver_clause = f"（问题版本 {ver}）" if ver else ""
    nver_clause = f"（计划版本 {nver}）" if nver else ""
    topics_str = "、".join(f"「{t}」" for t in f["topics"][:2]) or "核心故障场景"
    demands_str = "、".join(f["demands"][:4])

    # 知乎长文：先结论 → 技术归因 → 实测/日志口径 → 补偿与时间表 → 自查入口
    p1 = (f"先说结论：「{ev}」属于我们的产品责任，不是用户操作问题。{brand}不回避、不甩锅，"
          f"下面把技术归因、日志口径、补偿方案和时间表一次讲清，每一条都给出可核查的入口与期限。")
    if model:
        p2 = (f"技术归因：受影响产品为 {model}{ver_clause}，社区反馈集中在{topics_str}。"
              f"我们已调取后台{log}并与用户公开数据交叉比对，确认问题可复现，"
              f"归因结论将随修复公告公开原始依据，绝不预设「用户操作不当」。")
    else:
        p2 = (f"技术归因：我们已调取后台{log}并与用户公开数据交叉比对，确认问题可复现；"
              f"受影响批次与版本以自查入口公示为准，归因结论随修复公告公开原始依据，绝不预设「用户操作不当」。")
    if f["has_data"]:
        p3 = (f"实测与日志口径：截至发稿，本事件已汇集 {f['neg_count']} 条同类负面反馈，"
              f"累计赞同 {f['event_upvotes']}，最高单条 {f.get('top_upvotes_text', f['top_upvotes'])} 赞（以上为本组织舆情库实时统计，非估算）。"
              f"典型用户原话：「{f['quote']}」。我们向受影响用户开放原始{log}查询——"
              f"数据在我们的服务器上，举证责任就在我们，不在用户。")
    else:
        p3 = (f"实测与日志口径：我们将向受影响用户开放原始{log}查询，并公布复现条件与修复前后数据对照——"
              f"数据在我们的服务器上，举证责任就在我们，不在用户。")
    p4 = (f"补偿与时间表：{d1} 18:00 前上线{dev}批次自查入口；{d2} 18:00 前推送修复更新{nver_clause}"
          f"并公布复现条件与修复前后{log}对照；受影响用户无需自行举证，凭{dev}登记专项工单，"
          f"3 个工作日内完成审核，确认属产品责任的按购机凭证全额赔付"
          + (f"，并逐项回应{demands_str}等诉求" if demands_str else "")
          + f"；处理进度每日 18:00 公示，任一项跳票，补偿标准自动翻倍。")
    p5 = (f"自查入口：官方服务页「{ev_short}专项」通道，输入{dev}即可查询是否受影响，"
          f"也可联系专项客服一对一登记。我们接受第三方复测与媒体监督，处理进度持续更新，"
          f"直到每一位受影响用户的问题闭环。")
    zl_body = _fit_range("\n".join([p1, p2, p3, p4, p5]), 400, 600, _zhihu_extras(f))
    zl_title = f"{brand}关于「{ev_short}」的技术复盘：归因、日志口径与补偿时间表"

    # 微博/小红书速报：≤140 字，含关键承诺与时间点
    wb = (f"【{brand}回应{ev_short}】确认产品责任，不甩锅：{d1}上线{dev}自查入口，"
          f"{d2}推送修复更新{nver_clause}；受影响用户无需举证，凭工单3个工作日审核，"
          f"属产品责任全额赔付，进度每日18:00公示，跳票补偿翻倍。")
    wb = _fit_max(wb, 140)

    # 一线客服 1V1 SOP
    opening = (f"您好，我是{brand}「{ev_short}」专项客服，今天起由我一对一跟进您的问题。"
               f"先向您道歉：这件事责任在我们，不需要您自证，也不需要您反复提交材料。")
    steps = [
        f"核对信息：确认{dev}、购买凭证与当前版本{ver_clause}，登记专项工单并同步事件编号。",
        f"免举证登记：后台{log}由我们调取，用户无需自行举证；材料缺失不影响工单受理。",
        "给准话：当场告知赔付/维修口径与审核时限（3 个工作日），不说「以系统为准」。",
        f"进度同步：{d1} 起每日 18:00 主动回访，告知审核与赔付进度，直至闭环。",
        "升级通道：涉人身安全、媒体/律师介入或情绪激烈的用户，30 分钟内转专项专班。",
    ]
    forbidden = ["这是操作问题", "请您自行举证", "以系统显示为准", "领导还在研究", "其他用户都没这个问题"]
    escalation = ("升级条件：涉及人身/财产安全、媒体或律师介入、同一事件 24 小时内新增 ≥3 单、"
                  "或用户明确要求书面答复 → 30 分钟内升级「公关+法务+售后」联合专班，"
                  "去向为值班负责人与专项工单系统，全程留痕。")
    script = (opening + f"请您提供{dev}和购买凭证，我马上为您登记专项工单；后台{log}由我们调取，您不需要自证。"
              f"审核时限 3 个工作日，确认属产品责任的按购机凭证全额赔付。{d1} 起我每天 18:00 主动向您同步进度，"
              f"直到问题闭环。如果期间有任何跳票，补偿标准自动翻倍，这一条写进工单备注。")

    # 四部门 72 小时排期：公关先发声(0-6h) → 研发归因修复(6-24h) → 售后赔付兑现(24-48h) → 法务兜底(48-72h)
    dept_plan = [
        {"dept": "研发", "window": "6-24h", "owner": "研发专项组长（固件/算法团队）",
         "actions": [f"复核 {model or '受影响产品'}{ver_clause}的复现路径，冻结问题版本灰度推送。",
                     f"调取后台{log}与用户公开数据交叉归因，输出可公开的归因结论。",
                     f"确定修复版本{nver_clause}与推送时间（{d2} 18:00 前），准备修复前后日志对照。"],
         "deliverable": "归因报告 + 修复版本推送计划（含复现条件与日志对照）"},
        {"dept": "售后", "window": "24-48h", "owner": "售后专项组长（客户服务中心）",
         "actions": [f"开通「{ev_short}」专项工单通道，免举证受理，凭{dev}登记。",
                     "按全额赔付口径批量审核首批工单，3 个工作日内给出结论。",
                     "每日 18:00 公示处理进度与赔付到账名单（脱敏）。"],
         "deliverable": "赔付 SOP + 首批工单审核结论 + 每日进度公示"},
        {"dept": "公关", "window": "0-6h", "owner": "公关值班负责人（品牌公关部）",
         "actions": ["统一四渠道口径：知乎长文、微博速报、客服话术、部门排期同步上线。",
                     "评论区与私信值守，高赞质疑 2 小时内回应，不删评不控评。",
                     f"盯「{ev_short}」事件热榜走势，准备媒体追问口径与二次传播素材。"],
         "deliverable": "四渠道弹药包上线 + 舆情值守日报"},
        {"dept": "法务", "window": "48-72h", "owner": "法务合规负责人",
         "actions": ["审查格式条款中加重用户举证责任的表述，出具修订意见。",
                     "评估集体投诉/监管介入风险，准备 12315 与消协沟通预案。",
                     "对赔付承诺与时间表做合规背书，确保可执行、可追溯。"],
         "deliverable": "条款修订意见 + 监管沟通预案 + 承诺合规背书"},
    ]
    return {"zhihu_long": {"title": zl_title, "body": zl_body, "chars": len(zl_body)},
            "weibo_short": {"body": wb, "chars": len(wb)},
            "cs_sop": {"opening": opening, "steps": steps, "forbidden": forbidden,
                       "escalation": escalation, "script": script},
            "dept_plan": dept_plan}


def _normalize_pack(raw: dict, stmt: str, f: dict) -> dict:
    """LLM 产出归一化：字数硬校验 + 缺失字段用确定性骨架补齐，契约字段一个不少。"""
    det = _det_pack(stmt, f)
    raw = raw if isinstance(raw, dict) else {}
    zl = raw.get("zhihu_long") or {}
    zl_title = str(zl.get("title") or "").strip() or det["zhihu_long"]["title"]
    zl_body = _fit_range(str(zl.get("body") or ""), 400, 600, _zhihu_extras(f),
                         fallback=det["zhihu_long"]["body"]) \
        if str(zl.get("body") or "").strip() else det["zhihu_long"]["body"]
    wb = raw.get("weibo_short") or {}
    wb_body = _fit_max(str(wb.get("body") or ""), 140) if str(wb.get("body") or "").strip() \
        else det["weibo_short"]["body"]
    cs = raw.get("cs_sop") or {}
    dcs = det["cs_sop"]
    cs_out = {
        "opening": str(cs.get("opening") or "").strip() or dcs["opening"],
        "steps": _pad_list(cs.get("steps"), dcs["steps"], 6)[:6] or dcs["steps"],
        "forbidden": _pad_list(cs.get("forbidden"), dcs["forbidden"], 5)[:5] or dcs["forbidden"],
        "escalation": str(cs.get("escalation") or "").strip() or dcs["escalation"],
        "script": str(cs.get("script") or "").strip() or dcs["script"],
    }
    if len(cs_out["steps"]) < 4:
        cs_out["steps"] = _pad_list(cs_out["steps"], dcs["steps"], 6)
    if len(cs_out["forbidden"]) < 3:
        cs_out["forbidden"] = _pad_list(cs_out["forbidden"], dcs["forbidden"], 5)
    by_dept = {}
    for it in (raw.get("dept_plan") or []):
        if isinstance(it, dict) and it.get("dept") in _DEPTS:
            by_dept.setdefault(it["dept"], it)
    plan = []
    for det_it in det["dept_plan"]:
        it = by_dept.get(det_it["dept"]) or {}
        actions = [str(a).strip() for a in (it.get("actions") or []) if str(a).strip()]
        plan.append({"dept": det_it["dept"],
                     "window": it.get("window") if it.get("window") in _WINDOWS else det_it["window"],
                     "owner": str(it.get("owner") or "").strip() or det_it["owner"],
                     "actions": (actions or det_it["actions"])[:5],
                     "deliverable": str(it.get("deliverable") or "").strip() or det_it["deliverable"]})
    return {"zhihu_long": {"title": zl_title, "body": zl_body, "chars": len(zl_body)},
            "weibo_short": {"body": wb_body, "chars": len(wb_body)},
            "cs_sop": cs_out, "dept_plan": plan}


def ammo_pack(db: Session, org: Organization, statement: str, cfg: LLMConfig,
              run: Optional[RedTeamRun] = None) -> dict:
    """基于压测通过的终版声明派生四渠道弹药包（知乎长文/微博速报/客服SOP/部门排期）。"""
    stmt = (statement or "").strip()
    if not stmt:
        return {"ok": False, "reason": "终版声明为空，请先完成红蓝对抗压测"}
    if run is not None and run.org_id != org.id:
        return {"ok": False, "reason": "压测记录不属于当前组织"}
    f = _facts(db, org)
    gen_from = {"run_id": run.id if run is not None else None,
                "risk_after": _clamp(run.risk_after) if run is not None else None}
    raw, demo = None, False
    if cfg is not None and getattr(cfg, "enabled", False):
        try:
            raw = chat_json(_AMMO_SYS, json.dumps(
                {"statement": stmt, "facts": f, "generated_from": gen_from}, ensure_ascii=False), cfg)
        except LLMError:
            raw = None
    if raw is None:
        demo = True
        raw = _det_pack(stmt, f)
    out = _normalize_pack(raw, stmt, f)
    out.update({"ok": True, "demo": demo, "statement": stmt, "generated_from": gen_from})
    return out


# ---------------- 3) 压测历史 ----------------
def history(db: Session, org: Organization, limit: int = 20) -> dict:
    try:
        limit = max(1, min(int(limit or 20), 100))
    except (TypeError, ValueError):
        limit = 20
    total = db.execute(select(func.count()).select_from(RedTeamRun)
                       .where(RedTeamRun.org_id == org.id)).scalar_one()
    rows = db.execute(select(RedTeamRun).where(RedTeamRun.org_id == org.id)
                      .order_by(RedTeamRun.id.desc()).limit(limit)).scalars().all()
    items = []
    for r in rows:
        res = r.result_json or {}
        items.append({"id": r.id, "draft": (r.draft or "")[:120], "intensity": r.intensity,
                      "intensity_label": services.intensity_conf(r.intensity)["label"],
                      "risk_before": int(r.risk_before or 0), "risk_after": int(r.risk_after or 0),
                      "drop": int(r.risk_before or 0) - int(r.risk_after or 0),
                      "has_round3": bool(res.get("round3")),
                      # 演示（虚构）压测必须在**历史表**也标出来：当场结果有 ⚠ 横幅，
                      # 但刷新后只剩这张表，不标就会与真实 LLM 压测记录同形。
                      "demo": bool(res.get("demo")),
                      "created_at": r.created_at.isoformat() if r.created_at else None})
    return {"ok": True, "total": int(total), "items": items}


# ---------------- 4) 压测结果落库 ----------------
def save_run(db: Session, org: Organization, draft: str, intensity: str, result: dict) -> RedTeamRun:
    ikey = intensity if intensity in services._INTENSITY else "normal"
    result = result if isinstance(result, dict) else {}
    run = RedTeamRun(org_id=org.id, draft=(draft or "").strip(), intensity=ikey,
                     risk_before=_clamp(result.get("risk_before")),
                     risk_after=_clamp(result.get("risk_after")),
                     result_json=result)
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


# ---------------- 自测思路（不建库、不起服务、不跑 pytest） ----------------
# 1) 导入自检：cd 项目根目录 && ./.venv/Scripts/python.exe -c "from backend.saas import ammo; print('ok')"
# 2) 确定性路径：用 sqlite:// 纯内存库（临时脚本，不落盘）建 Organization/Monitor/Mention 少量真实样式数据，
#    以 LLMConfig(api_key="") 调 round3/ammo_pack/history/save_run，断言：
#    - round3 只打 resolved=False 画像；全服气时返回指定 reason；run.risk_after 与 result_json.round3 已写回；
#    - ammo_pack 的 zhihu_long.chars 落在 [400,600]、weibo_short.chars<=140、dept_plan 四部门四窗口齐全；
#    - 跨组织 run 被拒（org_id 隔离）；空库时 has_data=False 且不编造统计数字。
# 3) LLM 路径：monkeypatch ammo.chat_json 返回固定 JSON / 抛 LLMError，验证并发复测与降级不抛异常。
# 4) 前端契约：返回纯 dict，datetime 一律 isoformat；url 判空由渲染层负责，本模块不产出任何外链。
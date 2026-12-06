"""高管级深度战报：可打印 HTML/PDF 渲染 + 情报组装。

设计约束：
- 全部数字与证据来自传入的 rep.summary / intel（均由 mentions 表真实聚合），本模块不编造任何统计。
- HTML 完全自包含：内联 CSS、系统字体栈、零外部 CDN/字体/JS 依赖；打印按钮仅用 onclick，Ctrl+P 同样可用。
- intelligence / ammo 由同事并行开发，字段名未最终冻结 → 渲染层用 _pick 多别名防御式取值，任一缺失都如实降级。

自测思路（不建库、不启服务、不跑 pytest）：
1) 导入自测：./.venv/Scripts/python.exe -c "from backend.saas import briefing; print('ok')"
2) 纯字符串自测：SimpleNamespace 伪造 rep/org + 手工 intel dict 调 render_report_html，断言：
   以 <!DOCTYPE html> 开头；含 @media print / @page / 6 个章节标题 / window.print() 按钮；
   url=None 时输出不含 http:// 与 https:// 外链；<script> 注入被 _esc 转义；
   空 intel 时第 6 章回退为真实数据 72h 排期 + 「终版声明待压测生成」，不出现伪造压测分。
3) build_intel 冒烟：内存 SQLite（sqlite://，不落盘）插两个组织的 mentions，验证多租户隔离、
   open 告警计数、事件引用/状态兜底；intelligence 缺失时全部空结构兜底不崩。
"""
from __future__ import annotations

import datetime as dt
import html
import inspect
import math
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Alert, CrisisEventState, Mention, Organization, Report
from .services import influence_weight

# ---------------- 基础工具 ----------------


def _esc(v: Any) -> str:
    """所有插入 HTML 的文本必须过这里（防 XSS）。"""
    return html.escape("" if v is None else str(v), quote=True)


def _pick(d: Any, *keys: str, default: Any = None) -> Any:
    """多别名防御式取值：intelligence 字段名未冻结，命中第一个非 None 键。"""
    if not isinstance(d, dict):
        return default
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return default


def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _i(v: Any) -> Optional[int]:
    f = _f(v)
    return int(f) if f is not None else None


def _as_list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _fmt_int(v: Any) -> str:
    i = _i(v)
    return f"{i:,}" if i is not None else "—"


def _pct(v: Any) -> str:
    """比率/百分数自适应：本代码库惯例 0..1 为比率（round(x,3)），>1 视为已是百分数。"""
    f = _f(v)
    if f is None:
        return "—"
    if 0.0 <= f <= 1.0:
        f *= 100.0
    r = round(f, 1)
    return f"{int(r)}%" if r == int(r) else f"{r}%"


def _fmt_score(v: Any) -> str:
    f = _f(v)
    if f is None:
        return _esc(v) if v not in (None, "") else "—"
    r = round(f, 1)
    return str(int(r)) if r == int(r) else str(r)


def _fmt_dt(v: Any) -> str:
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, dt.date):
        return v.isoformat()
    return _esc(v) if v else "—"


def _fmt_day(v: Any) -> str:
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, dt.date):
        return v.isoformat()
    s = str(v or "")
    return s[:10] if len(s) >= 10 and s[4:5] == "-" else (s or "—")


_SEV = {"low": "低", "medium": "中", "high": "高", "critical": "危急"}
_SEV_RANK = {"low": 1, "medium": 2, "high": 3, "critical": 4}
# 事件状态文案必须与 intelligence._EVENT_STATUSES / intel.js STATUS_LABEL 同源。
# 从前这里写「监测中」：随包语料是历史快照、聚类事件从无人工流转记录，status 一律回落
# monitoring，于是导出的 HTML 战报页眉写「历史快照」、正文每行却挂「监测中」——
# 同一份文档自相矛盾，且与 App 情报中心的「待处置」是同一个键的两种说法。
_STATUS = {"monitoring": "待处置", "responding": "处置中", "redteamed": "已压测", "resolved": "已闭环"}
_SENTI = {"positive": "正面", "negative": "负面", "neutral": "中性"}


def _sev_badge(v: Any) -> str:
    key = str(v or "").strip().lower()
    if key in _SEV:
        return f'<span class="badge sev-{key}">{_SEV[key]}</span>'
    f = _f(v)
    if f is not None:                      # 数值严重度 → 阈值分档（规则允许，非编造）
        key = "critical" if f >= 80 else "high" if f >= 60 else "medium" if f >= 40 else "low"
        return f'<span class="badge sev-{key}">{_SEV[key]} {_fmt_score(f)}</span>'
    return _esc(v) if v not in (None, "") else '<span class="muted">—</span>'


def _status_badge(v: Any) -> str:
    key = str(v or "").strip().lower()
    if key in _STATUS:
        return f'<span class="badge st-{key}">{_STATUS[key]}</span>'
    if v in (None, ""):                    # 无人工流转记录 → 模型默认 monitoring
        return '<span class="badge st-monitoring">待处置</span>'
    return _esc(v)


def _senti_fmt(v: Any) -> str:
    f = _f(v)
    if f is not None:
        cls = "pos" if f > 0.05 else "neg" if f < -0.05 else "muted"
        return f'<span class="{cls}">{f:+.2f}</span>'
    key = str(v or "").strip().lower()
    if key in _SENTI:
        cls = "pos" if key == "positive" else "neg" if key == "negative" else "muted"
        return f'<span class="{cls}">{_SENTI[key]}</span>'
    return _esc(v) if v not in (None, "") else '<span class="muted">—</span>'


def _meta_get(meta: Any, mid: Any) -> dict:
    """证据元数据索引（build_intel 提供）；兼容 int/str 键（JSON 往返后键变 str）。"""
    if not isinstance(meta, dict) or mid is None:
        return {}
    for k in (mid, str(mid), _i(mid)):
        if k is not None and isinstance(meta.get(k), dict):
            return meta[k]
    return {}


def _evidence(author: Any, upvotes: Any, mid: Any, url: Any = None, is_demo: Any = None) -> str:
    """证据行：@答主 · ▲赞同 · #M<id>。url 为空绝不渲染链接，更不伪造 zhihu 外链。

    V14：is_demo 三态 —— True 标「离线演示」，False 标「真实采集」，None 不标。
    HTML 战报此前只在报告级挂演示标签，逐条证据行零标记，导出后单看一条无法分辨来源。
    """
    bits = []
    if author not in (None, ""):
        bits.append("@" + _esc(author))
    if upvotes is not None:
        bits.append("▲" + _fmt_int(upvotes))
    if mid not in (None, ""):
        bits.append("#M" + _esc(mid))
    if not bits:
        return ""
    line = " · ".join(bits)
    if is_demo is True:
        line += ' · <span class="tag">离线演示</span>'
    elif is_demo is False:
        line += ' · <span class="tag">真实采集</span>'
    u = str(url or "")
    if u.startswith(("https://", "http://")):   # 仅真实存在的外链才渲染
        line += f' · <a href="{_esc(u)}" rel="noopener">原文 ↗</a>'
    return f'<span class="ev">{line}</span>'


def _quote(q: Any, meta: Any, label: str = "") -> str:
    """原文引用块：文本逐字来自 DB/情报层，元数据缺失时从 mention_meta 补齐。"""
    if isinstance(q, str):
        d: dict = {"text": q}
    elif isinstance(q, dict):
        d = q
    else:
        return ""
    text = _pick(d, "text", "quote", "content", "body")
    if text in (None, ""):
        return ""
    mid = _pick(d, "mention_id", "id", "mid")
    author = _pick(d, "author", "name")
    up = _pick(d, "upvotes", "ups")
    url = _pick(d, "url")
    m = _meta_get(meta, mid)
    if m:
        author = author if author not in (None, "") else m.get("author")
        up = up if up is not None else m.get("upvotes")
        url = url or m.get("url")
    # 溯源优先取证据行自带的键，缺失再回落 mention_meta；两处都没有就保持 None（不标）。
    demo = _pick(d, "is_demo")
    if demo is None and m:
        demo = m.get("is_demo")
    text = str(text)
    if len(text) > 240:                    # 展示截断（前缀仍逐字），不篡改原文
        text = text[:240] + "…"
    lab = f'<b class="ql">{_esc(label)}</b>　' if label else ""
    return f'<div class="quote"><span class="qt">{lab}「{_esc(text)}」</span>{_evidence(author, up, mid, url, demo)}</div>'


def _table(headers: list, rows: list) -> str:
    """rows 单元格：str=已转义 HTML；tuple(cls, html)=带样式（如右对齐数字）。"""
    th = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    trs = []
    for r in rows:
        tds = []
        for c in r:
            if isinstance(c, tuple):
                tds.append(f'<td class="{_esc(c[0])}">{c[1]}</td>')
            else:
                tds.append(f"<td>{c}</td>")
        trs.append("<tr>" + "".join(tds) + "</tr>")
    return f'<table><thead><tr>{th}</tr></thead><tbody>{"".join(trs)}</tbody></table>'


def _num(v: Any) -> tuple:
    return ("num", _fmt_int(v))


def _empty(msg: str) -> str:
    return f'<div class="empty">{_esc(msg)}</div>'


def _chapter(num: int, title: str, body: str, n: Any, page_break: bool = True) -> str:
    pb = " page-break" if page_break else ""
    foot = "数据来源：mentions 表动态聚合" + (f" · 共 {_fmt_int(n)} 条" if _i(n) is not None else "")
    return (f'<section class="chapter{pb}"><h2><span class="chip">{num}</span>{_esc(title)}</h2>'
            f'{body}<div class="foot">{foot}</div></section>')


# ---------------- 第 1 章：高管一页纸摘要 ----------------


def _sev_rank(v: Any) -> float:
    key = str(v or "").strip().lower()
    if key in _SEV_RANK:
        return float(_SEV_RANK[key])
    f = _f(v)
    return (f / 25.0) if f is not None else 0.0


def _top_event(events: list) -> Optional[dict]:
    evs = [e for e in events if isinstance(e, dict)]
    if not evs:
        return None
    unresolved = [e for e in evs if str(_pick(e, "status", "state", default="")).lower() != "resolved"]
    pool = unresolved or evs
    return max(pool, key=lambda e: (_sev_rank(_pick(e, "severity", "level", "risk")),
                                    _f(_pick(e, "weighted_negative", "weighted_neg", "weighted_negative_ratio")) or 0.0,
                                    _f(_pick(e, "upvotes", "upvotes_total", "total_upvotes")) or 0.0))


def _top_defect(defects: list) -> Optional[dict]:
    ds = [d for d in defects if isinstance(d, dict)]
    if not ds:
        return None
    return max(ds, key=lambda d: (_f(_pick(d, "upvotes", "upvotes_total", "total_upvotes")) or 0.0,
                                  _f(_pick(d, "freq", "count", "frequency", "n")) or 0.0))


def _recommendations(brief: dict, intel: dict) -> list:
    """3 条决策建议：优先 LLM 简报 pr_actions；不足时用真实事件/缺陷/竞品/KOL 数据补齐（模板骨架+真数字）。"""
    recs: list = []
    for a in _as_list(brief.get("pr_actions"))[:3]:
        if isinstance(a, dict) and (a.get("scene") or a.get("draft")):
            recs.append((a.get("scene") or "公关回应", a.get("draft") or ""))
    events = _as_list(intel.get("events"))
    defects = _as_list(_pick(intel.get("voc"), "defects", default=[]))
    if len(recs) < 3:
        ev = _top_event(events)
        if ev:
            name = _pick(ev, "name", "title", "event_name", "label", "event_key", "key", default="未命名事件")
            cnt = _fmt_int(_pick(ev, "mentions", "count", "n", "mention_count"))
            up = _fmt_int(_pick(ev, "upvotes", "upvotes_total", "total_upvotes"))
            wn = _pct(_pick(ev, "weighted_negative", "weighted_neg", "weighted_negative_ratio"))
            recs.append((f"优先处置「{name}」危机事件",
                         f"该事件 {cnt} 条提及、累计赞同 {up}、加权负面 {wn}。建议公关部 24h 内出具回应草稿并完成红蓝压测，客服部同步开通专项通道。"))
    if len(recs) < 3:
        d = _top_defect(defects)
        if d:
            dim = _pick(d, "dim", "dimension", "name", "defect", "topic", default="未命名缺陷")
            freq = _fmt_int(_pick(d, "freq", "count", "frequency", "n"))
            up = _fmt_int(_pick(d, "upvotes", "upvotes_total", "total_upvotes"))
            models = _join_any(_pick(d, "models", "model", default=[]))
            fw = _join_any(_pick(d, "firmware", "firmwares", "fw", "versions", default=[]))
            extra = "；".join(x for x in (f"涉及型号 {models}" if models else "", f"固件 {fw}" if fw else "") if x)
            recs.append((f"推动研发修复「{dim}」缺陷",
                         f"频次 {freq}、累计赞同 {up}{('（' + extra + '）') if extra else ''}。建议研发 72h 内给出复现结论与修复排期，对外口径由公关统一。"))
    if len(recs) < 3:
        bc = intel.get("battlecard") if isinstance(intel.get("battlecard"), dict) else {}
        worst, worst_gap = None, 0.0
        for row in _as_list(_pick(bc, "dims", "dimensions", "rows", "matrix", "cards", default=[])):
            if not isinstance(row, dict):
                continue
            us, them = _f(_pick(row, "us", "us_score", "ours", "our_score")), _f(_pick(row, "them", "rival_score", "comp", "competitor_score", "theirs", "comp_score"))
            gap = _f(_pick(row, "diff", "gap", "delta"))
            if gap is None and us is not None and them is not None:
                gap = us - them
            if gap is not None and gap < worst_gap:
                worst, worst_gap = row, gap
        if worst is not None:
            dim = _pick(worst, "dim", "dimension", "name", "point", default="未知维度")
            recs.append((f"竞品对标补强「{dim}」",
                         f"该维度我方落后竞品 {_fmt_score(abs(worst_gap))} 分。建议产品与市场联合输出实测对比内容，优先在知乎高赞问题下专业答疑。"))
        else:
            lists = _pick(intel.get("kols"), "lists", default={})
            n_ev = 0
            if isinstance(lists, dict):
                for k, v in lists.items():
                    if _kol_order(k) == 2 or "取证" in _kol_label(k):
                        n_ev += len(_as_list(v))
            if n_ev:
                # 旧文案建议「24h 内公证/区块链存证」——那是把单次大模型标记当成事实认定，
                # 对真实具名机构媒体发起取证。改为先人工复核，复核属实才谈存证。
                recs.append(("软广水军线索复核",
                             f"模型标注出 {n_ev} 位疑似软广/水军答主（推断线索，非事实认定，误报率未核验）。"
                             f"建议 24h 内人工抽读其高赞原文核实；确认为有组织投放后再评估存证与合规路径，"
                             f"不得仅凭模型标记对具名作者采取行动。"))
    return recs[:3]


def _join_any(v: Any) -> str:
    if isinstance(v, list):
        return "、".join(str(x) for x in v if x not in (None, ""))
    return str(v) if v not in (None, "") else ""


def _s1(rep: Report, intel: dict, n: Any) -> str:
    s = getattr(rep, "summary", None) or {}
    brief = s.get("brief") if isinstance(s.get("brief"), dict) else {}
    stats = intel.get("stats") if isinstance(intel.get("stats"), dict) else {}
    total = _i(s.get("total"))
    if total is None:
        total = _i(intel.get("total"))
    neg = s.get("negative_ratio")
    if neg is None and isinstance(s.get("sentiment"), dict) and total:
        neg = (s["sentiment"].get("negative", 0) or 0) / total      # 真实计数推导，非编造
    if neg is None:
        neg = stats.get("negative_ratio")
    wneg = s.get("weighted_negative_ratio")
    if wneg is None:
        wneg = stats.get("weighted_negative_ratio")
    open_alerts = intel.get("open_alerts")
    if open_alerts is None:
        open_alerts = s.get("open_alerts")
    cards = (
        '<div class="cards">'
        f'<div class="card"><div class="k">总提及</div><div class="v">{_fmt_int(total)}</div></div>'
        f'<div class="card"><div class="k">声量负面占比</div><div class="v">{_pct(neg)}</div></div>'
        f'<div class="card hot"><div class="k">影响力加权负面占比</div><div class="v grad">{_pct(wneg)}</div></div>'
        f'<div class="card"><div class="k">待处理告警</div><div class="v">{_fmt_int(open_alerts)}</div></div>'
        "</div>"
    )
    overview = brief.get("overview") or ""
    if not overview:
        if total:
            risk = s.get("risk") if isinstance(s.get("risk"), dict) else stats.get("risk") or {}
            comp_n = s.get("competitor_mentions")
            if comp_n is None:
                comp_n = stats.get("competitor_mentions", 0)
            overview = (f"本期共监测 {total} 条提及，声量负面 {_pct(neg)}，影响力加权负面 {_pct(wneg)}；"
                        f"高风险 {risk.get('high', 0)} 条、危急 {risk.get('critical', 0)} 条，竞品提及 {comp_n} 条。")
        else:
            overview = "本报告周期内暂无已分析提及数据，以下各章如实留空。"
    demo_tag = '<span class="tag">演示简报</span>' if brief.get("demo") else ""
    # 与 demo 正交：换真实语料后 demo=False，但正文仍是**模板草稿**（写死的公关话术），
    # 不标注就与真大模型简报完全同形，等于把模板文案冒充 AI 分析结论。
    tpl_tag = ('<span class="tag">模板草稿 · 非大模型生成</span>'
               if brief.get("source") == "template" else "")
    gr = brief.get("grounding_rate")
    gr_chip = f'<span class="tag ok">根因引用接地率 {_pct(gr)}</span>' if gr is not None else ""
    body = [cards, f'<h3 class="sub">核心舆情综述{demo_tag}{tpl_tag}{gr_chip}</h3><p class="lead">{_esc(overview)}</p>']
    rcs = [rc for rc in _as_list(brief.get("root_causes")) if isinstance(rc, dict) and rc.get("quote")][:3]
    if rcs:
        body.append('<h3 class="sub">负面根因（逐字原文佐证）</h3>')
        meta = intel.get("mention_meta")
        for rc in rcs:
            body.append(_quote({"text": rc.get("quote"), "mention_id": rc.get("mention_id")}, meta,
                               label=str(rc.get("cause") or "根因")))
    recs = _recommendations(brief, intel)
    body.append('<h3 class="sub">决策建议（Top 3）</h3>')
    if recs:
        lis = "".join(f'<li><b>{_esc(t)}</b><p>{_esc(b)}</p></li>' for t, b in recs)
        body.append(f'<ol class="recs">{lis}</ol>')
    else:
        body.append(_empty("本期无负面事件 / 缺陷 / 竞品差距信号，维持常规监测即可。"))
    return _chapter(1, "高管一页纸摘要", "".join(body), n, page_break=False)


# ---------------- 第 2 章：危机事件表 ----------------


def _s2(intel: dict, n: Any) -> str:
    events = [e for e in _as_list(intel.get("events")) if isinstance(e, dict)]
    if not events:
        return _chapter(2, "危机事件表", _empty("本期未聚类出危机事件（mentions 无负面聚集信号）。"), n)
    meta = intel.get("mention_meta")
    rows, quotes = [], []
    for ev in events:
        name = _pick(ev, "name", "title", "event_name", "label", "event_key", "key", default="未命名事件")
        qurl = str(ev.get("question_url") or "")
        name_html = _esc(name) + (f' <a href="{_esc(qurl)}" rel="noopener">原问题 ↗</a>' if qurl.startswith(("https://", "http://")) else "")
        rows.append([
            name_html,
            _num(_pick(ev, "mentions", "count", "n", "mention_count")),
            _num(_pick(ev, "upvotes", "upvotes_total", "total_upvotes", "sum_upvotes")),
            ("num", _pct(_pick(ev, "weighted_negative", "weighted_neg", "weighted_negative_ratio", "neg_weighted"))),
            _esc(_fmt_day(_pick(ev, "start_date", "first_day", "peak_date", "peak_day", "start_day", "first_seen", "onset", "start", "day"))),
            _sev_badge(_pick(ev, "severity", "level", "risk", "risk_level")),
            _status_badge(_pick(ev, "status", "state")),
        ])
        q = _pick(ev, "top_quote", "quote", "evidence", "top_mention", "sample")
        if q is None:
            qs = _as_list(ev.get("quotes")) or _as_list(ev.get("top_quotes"))
            q = qs[0] if qs else None
        if q is not None:
            quotes.append(_quote(q, meta, label=str(name)))
        else:
            quotes.append(f'<div class="quote"><span class="qt"><b class="ql">{_esc(name)}</b>　<span class="muted">（该事件暂无可引用原文）</span></span></div>')
    body = (_table(["事件名", "提及数", "累计赞同", "加权负面", "起爆日", "严重度", "处置状态"], rows)
            + '<h3 class="sub">每事件高危原文引用</h3>' + "".join(quotes))
    return _chapter(2, "危机事件表", body, n)


# ---------------- 第 3 章：六维竞品 Battlecard ----------------


def _bc_item(x: Any) -> str:
    if isinstance(x, dict):
        text = _pick(x, "text", "point", "dim", "dimension", "name", "desc", default="")
        q = _pick(x, "quote", "evidence")
        ev = _evidence(_pick(x, "author"), _pick(x, "upvotes"), _pick(x, "mention_id", "id"), _pick(x, "url"), _pick(x, "is_demo")) if q else ""
        return f"{_esc(text)}{('　「' + _esc(q) + '」') if q else ''}{ev}"
    return _esc(x)


def _soft_item(x: Any, meta: Any) -> str:
    """竞品软肋：{brand, dimension, score, evidence} → 品牌·维度·加权分 + 逐字原文佐证。"""
    if isinstance(x, dict) and (x.get("brand") or x.get("dimension")):
        head = " · ".join(str(v) for v in (x.get("brand"), _pick(x, "dimension", "dim", "name")) if v not in (None, ""))
        sc = _f(x.get("score"))
        if sc is not None:
            head += f"（加权 {_fmt_score(sc)} 分）"
        evd = x.get("evidence")
        return _esc(head) + (_quote(evd, meta) if evd else "")
    return _bc_item(x)


def _s3(intel: dict, n: Any) -> str:
    bc = intel.get("battlecard") if isinstance(intel.get("battlecard"), dict) else {}
    dims = [d for d in _as_list(_pick(bc, "dims", "dimensions", "rows", "matrix", "cards", default=[])) if isinstance(d, dict)]
    if not dims:
        reason = bc.get("reason") if bc.get("ok") is False else None
        return _chapter(3, "六维竞品 Battlecard",
                        _empty(reason or "暂无竞品对比数据（需监控配置竞品，且 mentions 中存在竞品提及）。"), n)
    comp = _pick(bc, "competitor", "competitor_name", "comp", default="")
    if not comp:
        comp = "、".join(str(r.get("brand")) for r in _as_list(bc.get("rivals")) if isinstance(r, dict) and r.get("brand"))
    us_brand = _pick(bc.get("us") if isinstance(bc.get("us"), dict) else {}, "brand", default="")
    rows, adv, weak = [], [], []
    for d in dims:
        dim = _pick(d, "dim", "dimension", "name", "point", default="未知维度")
        us, them = _pick(d, "us", "us_score", "ours", "our_score"), _pick(d, "them", "rival_score", "comp", "competitor_score", "theirs", "comp_score")
        diff = _f(_pick(d, "diff", "gap", "delta"))
        if diff is None and _f(us) is not None and _f(them) is not None:
            diff = round(_f(us) - _f(them), 1)                     # 真实差值计算
        verdict = _pick(d, "verdict", "judge", "result", "call")
        if verdict in (None, "") and diff is not None:
            verdict = "领先" if diff > 0.05 else "落后" if diff < -0.05 else "持平"
        dcls = "pos" if (diff or 0) > 0.05 else "neg" if (diff or 0) < -0.05 else "muted"
        dhtml = f'<span class="{dcls}">{("+" if diff > 0 else "") + _fmt_score(diff)}</span>' if diff is not None else "—"
        vcls = "pos" if str(verdict) == "领先" else "neg" if str(verdict) == "落后" else "muted"
        rows.append([_esc(dim), ("num", _fmt_score(us)), ("num", _fmt_score(them)), ("num", dhtml),
                     f'<span class="{vcls}">{_esc(verdict) if verdict not in (None, "") else "—"}</span>'])
        if diff is not None:
            (adv if diff > 0.05 else weak if diff < -0.05 else []).append(f"{_esc(dim)}（差 {('+' if diff > 0 else '') + _fmt_score(diff)}）")
    head_line = " · ".join(x for x in (f"我方：{_esc(us_brand)}" if us_brand else "", f"对标竞品：{_esc(comp)}" if comp else "") if x)
    overall = bc.get("verdict")
    body = [f'<p class="muted small">{head_line}</p>' if head_line else "",
            f'<p class="lead">{_esc(overall)}</p>' if overall else "",
            _table(["维度", "我方分", "竞品分", "差值", "判定"], rows)]
    advantages = [_bc_item(x) for x in _as_list(_pick(bc, "advantages", "strengths", "our_advantages", default=[]))] or adv
    weaknesses = [_bc_item(x) for x in _as_list(_pick(bc, "weaknesses", "gaps", "our_weaknesses", default=[]))] or weak
    body.append('<h3 class="sub">优势与短板小结</h3><div class="two">')
    body.append('<div class="col"><div class="col-t pos">我方优势</div>'
                + (f'<ul>{"".join(f"<li>{x}</li>" for x in advantages)}</ul>' if advantages else _empty("本期无领先维度。"))
                + "</div>")
    body.append('<div class="col"><div class="col-t neg">我方短板</div>'
                + (f'<ul>{"".join(f"<li>{x}</li>" for x in weaknesses)}</ul>' if weaknesses else _empty("本期无落后维度。"))
                + "</div></div>")
    meta = intel.get("mention_meta")
    soft = [_soft_item(x, meta) for x in _as_list(_pick(bc, "rival_soft_spots", "competitor_weaknesses", "soft_spots", "their_weaknesses", "comp_weaknesses", "competitor_gaps", default=[]))]
    body.append('<h3 class="sub">竞品软肋（可攻点）</h3>')
    body.append(f'<ul class="soft">{"".join(f"<li>{x}</li>" for x in soft)}</ul>' if soft else _empty("本期未捕获竞品软肋信号。"))
    method = bc.get("method")
    if method:
        body.append(f'<p class="muted small">计算口径：{_esc(method)}</p>')
    return _chapter(3, "六维竞品 Battlecard", "".join(body), n)


# ---------------- 第 4 章：VOC 研发缺陷单 ----------------


def _s4(intel: dict, n: Any) -> str:
    voc = intel.get("voc") if isinstance(intel.get("voc"), dict) else {}
    defects = [d for d in _as_list(voc.get("defects")) if isinstance(d, dict)]
    if not defects:
        return _chapter(4, "VOC 研发缺陷单", _empty("本期未聚合出研发缺陷（mentions 无产品缺陷类负面信号）。"), n)
    meta = intel.get("mention_meta")
    rows, all_q = [], []
    for d in defects:
        dim = _pick(d, "dim", "dimension", "name", "defect", "topic", default="未命名缺陷")
        rows.append([
            _esc(dim),
            _num(_pick(d, "freq", "count", "frequency", "n")),
            _num(_pick(d, "upvotes", "upvotes_total", "total_upvotes")),
            _sev_badge(_pick(d, "severity", "level", "risk")),
            _esc(_join_any(_pick(d, "models", "model", default=[])) or "—"),
            _esc(_join_any(_pick(d, "firmware", "firmwares", "fw", "versions", default=[])) or "—"),
        ])
        for q in _as_list(_pick(d, "quotes", "examples", "evidence", "samples", "mentions", default=[])):
            if isinstance(q, dict):
                all_q.append((dim, q))
            elif isinstance(q, str):
                all_q.append((dim, {"text": q}))
    body = [_table(["维度", "频次", "累计赞同", "严重度", "型号", "固件"], rows)]
    seen, uniq = set(), []
    for dim, q in all_q:
        mid = _pick(q, "mention_id", "id", "mid")
        key = mid if mid is not None else str(q.get("text"))[:60]
        if key in seen:
            continue
        seen.add(key)
        uniq.append((dim, q))
    uniq.sort(key=lambda t: -(_f(_pick(t[1], "upvotes", "ups")) or _f(_meta_get(meta, _pick(t[1], "mention_id", "id")).get("upvotes")) or 0.0))
    body.append('<h3 class="sub">Top 3 典型复现原文</h3>')
    if uniq:
        body.append("".join(_quote(q, meta, label=str(dim)) for dim, q in uniq[:3]))
    else:
        body.append(_empty("缺陷单暂无可引用复现原文。"))
    requests = [r for r in _as_list(voc.get("requests")) if isinstance(r, dict)][:8]
    if requests:
        rrows = [[_esc(_pick(r, "theme", "name", "request", "title", "dim", default="未命名需求")),
                  _num(_pick(r, "freq", "count", "n")),
                  _num(_pick(r, "upvotes", "upvotes_total", "total_upvotes"))] for r in requests]
        body.append('<h3 class="sub">功能需求清单（节选）</h3>' + _table(["需求", "频次", "累计赞同"], rrows))
    return _chapter(4, "VOC 研发缺陷单", "".join(body), n)


# ---------------- 第 5 章：KOL 沟通与取证名单 ----------------

_KOL_LABELS = {
    "pr_priority": "重点公关沟通", "seeding_candidates": "潜力种草合作", "legal_watch": "软广水军线索（待人工复核）",
    "contact": "沟通名单", "communicate": "沟通名单", "coop": "沟通名单", "cooperate": "沟通名单",
    "friendly": "沟通名单", "support": "沟通名单", "positive": "沟通名单", "沟通": "沟通名单",
    "evidence": "取证名单", "forensics": "取证名单", "legal": "取证名单", "troll": "取证名单",
    "attack": "取证名单", "negative": "取证名单", "取证": "取证名单",
    "watch": "观察名单", "monitor": "观察名单", "observe": "观察名单", "neutral": "观察名单",
    "risk": "观察名单", "观察": "观察名单",
}
_KOL_KEY_ORDER = {"pr_priority": 0, "contact": 0, "communicate": 0, "coop": 0, "cooperate": 0,
                  "friendly": 0, "support": 0, "positive": 0, "seeding_candidates": 1,
                  "watch": 1, "monitor": 1, "observe": 1, "neutral": 1,
                  "legal_watch": 2, "evidence": 2, "forensics": 2, "legal": 2, "troll": 2, "attack": 2, "negative": 2}


def _kol_label(key: str) -> str:
    k = str(key).strip().lower()
    return _KOL_LABELS.get(k, str(key))


def _kol_order(key: str) -> int:
    k = str(key).strip().lower()
    if k in _KOL_KEY_ORDER:
        return _KOL_KEY_ORDER[k]
    lab = _kol_label(key)
    return 2 if "取证" in lab else 0 if "沟通" in lab else 3


def _kol_table(items: list) -> str:
    rows = []
    for k in items:
        if not isinstance(k, dict):
            continue
        rows.append([
            _esc(_pick(k, "author", "name", "answerer", "nick", default="佚名")),
            _num(_pick(k, "posts", "count", "n", "mentions")),
            _num(_pick(k, "upvotes", "upvotes_total", "total_upvotes")),
            ("num", _senti_fmt(_pick(k, "avg_sentiment", "sentiment", "sentiment_avg", "avg_senti"))),
            # 含推广成分维度必须进高管战报：名下每篇都夹带推广的答主，
            # 卡面/表里只有「真实用户」会让读者拿去直接谈种草合作。
            _esc((str(k["ad_component_posts"]) + "/" + str(k.get("posts") or "?") + " 篇")
                 if k.get("ad_component_posts") else "—"),
            _esc(_pick(k, "reason", "why", "verdict", "judge", "reasoning", "note", default="—")),
        ])
    return _table(["答主", "发文", "累计赞同", "平均情感", "含推广成分", "判定理由"], rows) if rows else _empty("该名单本期为空。")


def _s5(intel: dict, n: Any) -> str:
    kd = intel.get("kols") if isinstance(intel.get("kols"), dict) else {}
    lists = kd.get("lists") if isinstance(kd.get("lists"), dict) else {}
    # 免责声明与名单同源（intelligence._LIST_DISCLAIMER），函数内导入避免模块环。
    from .intelligence import _LIST_DISCLAIMER
    warn = '<div class="in-note">⚠ ' + _esc(str(kd.get("list_disclaimer") or _LIST_DISCLAIMER)) + '</div>'
    # 名单构成（多数为单次标记 n=1）与免责声明同样必须进简报，
    # 否则「145 位线索」在简报里会被读成 145 个已坐实的水军。
    if kd.get("legal_watch_note"):
        warn += '<div class="in-note">⚠ ' + _esc(str(kd["legal_watch_note"])) + '</div>'
    body = []
    if lists and any(_as_list(v) for v in lists.values()):
        for key in sorted(lists.keys(), key=lambda k: (_kol_order(k), str(k))):
            items = _as_list(lists[key])
            body.append(f'<h3 class="sub">{_esc(_kol_label(key))}（{len(items)} 位）</h3>' + _kol_table(items))
    else:
        flat = [k for k in _as_list(kd.get("kols")) if isinstance(k, dict) and str(k.get("list") or "") != "none"]
        if not flat:
            return _chapter(5, "KOL 沟通与线索名单", _empty("本期无 KOL 名单信号（mentions 无高影响力答主聚集）。"), n)
        groups: dict = {}
        for k in flat:
            g = _pick(k, "list", "category", "type", "group", "bucket", default="KOL 总名单")
            groups.setdefault(str(g), []).append(k)
        for key in sorted(groups.keys(), key=lambda k: (_kol_order(k), k)):
            body.append(f'<h3 class="sub">{_esc(_kol_label(key))}（{len(groups[key])} 位）</h3>' + _kol_table(groups[key]))
    return _chapter(5, "KOL 沟通与线索名单", warn + "".join(body), n)


# ---------------- 第 6 章：72h 四部门应急 SOP + 红蓝终版声明 ----------------


def _dept_rows(plan: Any) -> list:
    """dept_plan 兼容 list[dict] / dict[dept -> dict|list|str] 两种形态。"""
    rows = []
    if isinstance(plan, list):
        rows = [r for r in plan if isinstance(r, dict)]
    elif isinstance(plan, dict):
        for dept, v in plan.items():
            if isinstance(v, dict):
                rows.append({"dept": dept, **v})
            elif isinstance(v, list):
                rows.append({"dept": dept, "actions": v})
            elif isinstance(v, str):
                rows.append({"dept": dept, "actions": v})
    return rows


def _actions_text(v: Any) -> str:
    if isinstance(v, list):
        parts = []
        for x in v:
            if isinstance(x, dict):
                parts.append(str(_pick(x, "text", "action", "task", "desc", default="")))
            elif x not in (None, ""):
                parts.append(str(x))
        return "；".join(p for p in parts if p)
    return str(v) if v not in (None, "") else ""


def _fallback_sop(intel: dict) -> list:
    """无 ammo 时基于真实 events/voc/kols 动态生成 72h 四部门排期（模板骨架 + 真数字，绝不编造压测结果）。"""
    ev = _top_event(_as_list(intel.get("events")))
    d = _top_defect(_as_list(_pick(intel.get("voc"), "defects", default=[])))
    lists = _pick(intel.get("kols"), "lists", default={})
    n_ev = 0
    if isinstance(lists, dict):
        for k, v in lists.items():
            if _kol_order(k) == 2 or "取证" in _kol_label(k):
                n_ev += len(_as_list(v))
    ev_name = str(_pick(ev, "name", "title", "event_name", "label", "event_key", "key", default="")) if ev else ""
    ev_stat = (f"（{_fmt_int(_pick(ev, 'mentions', 'count', 'n'))} 条提及 / 累计赞同 {_fmt_int(_pick(ev, 'upvotes', 'upvotes_total', 'total_upvotes'))}"
               f" / 加权负面 {_pct(_pick(ev, 'weighted_negative', 'weighted_neg', 'weighted_negative_ratio'))}）") if ev else ""
    dim = str(_pick(d, "dim", "dimension", "name", "defect", "topic", default="")) if d else ""
    models = _join_any(_pick(d, "models", "model", default=[])) if d else ""
    fw = _join_any(_pick(d, "firmware", "firmwares", "fw", "versions", default=[])) if d else ""
    d_stat = (f"（频次 {_fmt_int(_pick(d, 'freq', 'count', 'frequency', 'n'))} / 累计赞同 {_fmt_int(_pick(d, 'upvotes', 'upvotes_total', 'total_upvotes'))}"
              + (f"，型号 {models}" if models else "") + (f"，固件 {fw}" if fw else "") + "）") if d else ""
    return [
        {"dept": "公关部", "window": "0–6h",
         "actions": (f"锁定「{ev_name}」事件{ev_stat}，起草官方回应并完成红蓝对抗压测" if ev else "本期无危机事件，维持小时级例行巡检与热榜监测"),
         "deliverable": "回应草稿 + 压测风险分存档"},
        {"dept": "公关部", "window": "6–24h",
         "actions": "发布压测通过的终版声明，置顶知乎官方账号与相关问题高赞位",
         "deliverable": "终版声明上线记录"},
        {"dept": "公关部", "window": "24–72h",
         "actions": "跟踪事件声量与加权负面曲线，输出复盘并更新事件处置状态",
         "deliverable": "72h 复盘简报"},
        {"dept": "客服部", "window": "0–6h",
         "actions": (f"开通「{ev_name}」专项工单通道，主动联系高赞维权用户" if ev else "例行工单巡检，关注负面提及中的售后诉求"),
         "deliverable": "专项通道 + 首批用户触达记录"},
        {"dept": "客服部", "window": "6–24h",
         "actions": (f"登记「{dim}」缺陷受影响用户{d_stat}，统一补偿/换新口径" if d else "统一对外售后口径，避免各渠道承诺不一致"),
         "deliverable": "受影响用户台账"},
        {"dept": "客服部", "window": "24–72h",
         "actions": "每日向公关部同步工单量、解决率与用户情绪",
         "deliverable": "每日工单日报"},
        {"dept": "研发部", "window": "0–24h",
         "actions": (f"复现「{dim}」缺陷{d_stat}，定位根因" if d else "本期无高频缺陷信号，维持版本质量与固件回归监测"),
         "deliverable": "复现结论 + 根因报告"},
        {"dept": "研发部", "window": "24–72h",
         "actions": "输出修复版本与灰度推送排期，同步公关部形成对外口径",
         "deliverable": "修复排期表"},
        {"dept": "法务部", "window": "0–24h",
         "actions": (f"人工复核模型标注的 {n_ev} 位疑似软广/水军答主原文（模型推断，非事实认定）；"
                     f"复核属实后再对高赞内容做公证/区块链存证" if n_ev else "本期无线索对象，例行监测不实信息与侵权线索"),
         "deliverable": "人工复核结论 + 证据固定清单"},
        {"dept": "法务部", "window": "24–72h",
         "actions": "仅对人工复核确认的线索评估集体投诉与监管风险，准备法律口径与预案",
         "deliverable": "风险评估备忘"},
    ]


def _s6(intel: dict, n: Any) -> str:
    ammo = intel.get("ammo") if isinstance(intel.get("ammo"), dict) else {}
    plan_rows = _dept_rows(ammo.get("dept_plan"))
    fallback = not plan_rows
    if fallback:
        plan_rows = _fallback_sop(intel)
    headers = ["部门", "时间窗", "行动项"]
    has_owner = any(_pick(r, "owner", "lead", "pic") not in (None, "") for r in plan_rows)
    has_deliv = any(_pick(r, "deliverable", "output", "deliver", "kpi") not in (None, "") for r in plan_rows)
    if has_owner:
        headers.append("负责人")
    if has_deliv:
        headers.append("交付物")
    rows = []
    for r in plan_rows:
        row = [_esc(_pick(r, "dept", "department", "team", default="—")),
               _esc(_pick(r, "window", "time", "hours", "phase", "slot", "time_window", default="—")),
               _esc(_actions_text(_pick(r, "actions", "tasks", "action", "todo", "items", "plan")) or "—")]
        if has_owner:
            row.append(_esc(_pick(r, "owner", "lead", "pic", default="—")))
        if has_deliv:
            row.append(_esc(_pick(r, "deliverable", "output", "deliver", "kpi", default="—")))
        rows.append(row)
    note = ('<p class="muted small">未检测到压测弹药包，下表为基于本期真实事件 / 缺陷 / 名单数据动态生成的 72h 排期。</p>'
            if fallback else '<p class="muted small">排期来自红蓝对抗弹药包（ammo.dept_plan）。</p>')
    body = [note, _table(headers, rows), '<h3 class="sub">红蓝对抗终版声明</h3>']
    st = intel.get("statement")
    text, rb, ra, intensity, demo = "", None, None, "", False
    if isinstance(st, dict):
        text = str(_pick(st, "rewrite", "statement", "text", "final", "content", default="") or "")
        rb, ra = _i(st.get("risk_before")), _i(st.get("risk_after"))
        intensity = str(st.get("intensity_label") or "")
        demo = bool(st.get("demo"))
    elif isinstance(st, str):
        text = st.strip()
    if not text:
        rt = intel.get("redteam") if isinstance(intel.get("redteam"), dict) else {}
        text = str(_pick(rt, "rewrite", "statement", default="") or "")
        rb, ra = _i(rt.get("risk_before")), _i(rt.get("risk_after"))
    if text:
        chips = ""
        if rb is not None and ra is not None:
            chips = f'<span class="tag">压测前风险 {rb}</span><span class="tag ok">压测后风险 {ra}</span>'
        if intensity:
            chips += f'<span class="tag">{_esc(intensity)}</span>'
        if demo:
            chips += '<span class="tag">演示存档</span>'
        body.append(f'<div class="statement"><div class="st-head">终版声明{chips}</div><p class="serif">{_esc(text)}</p></div>')
    else:
        body.append('<div class="pending"><b>终版声明待压测生成</b>'
                    '<p>在「公关压测」完成红蓝对抗（pr_redteam）后，终版声明与压测前后风险分将自动归档至此处。'
                    '本报告不编造压测结果。</p></div>')
    return _chapter(6, "72h 四部门应急 SOP 与红蓝终版声明", "".join(body), n)


# ---------------- 内联样式（零外部依赖；A4 打印分页） ----------------

_CSS = """
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:#fff;color:#1b1f2a;
  font-family:"PingFang SC","Microsoft YaHei",system-ui,-apple-system,"Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}
.page{max-width:920px;margin:0 auto;padding:26px 30px 40px}
.serif,.qt{font-family:Georgia,"Times New Roman","Songti SC","SimSun",serif}
.grad{background:linear-gradient(120deg,#2f6df0,#7c4dff,#c026d3);-webkit-background-clip:text;background-clip:text;
  -webkit-text-fill-color:transparent;color:transparent;print-color-adjust:exact;-webkit-print-color-adjust:exact}
.muted{color:#6b7280}.small{font-size:12.5px}.pos{color:#12a37a}.neg{color:#d43f36}
.toolbar{display:flex;justify-content:flex-end;align-items:center;gap:12px;margin-bottom:14px}
button.print{border:none;border-radius:10px;padding:10px 18px;font-size:14px;font-weight:700;color:#fff;cursor:pointer;
  background:linear-gradient(120deg,#2f6df0,#7c4dff,#c026d3);box-shadow:0 6px 18px rgba(80,70,220,.18);font-family:inherit}
button.print:hover{filter:brightness(1.06)}
.cover{border-bottom:2px solid #e6e9f2;padding-bottom:18px;margin-bottom:6px}
.cover .brand{font-size:20px;font-weight:900;letter-spacing:.5px}
.cover .tagline{color:#6b7280;font-size:12.5px;margin-top:3px}
.cover h1{font-size:29px;line-height:1.32;margin:12px 0 10px;font-weight:900}
.meta{display:flex;flex-wrap:wrap;gap:6px 24px;color:#6b7280;font-size:13px}
.meta b{color:#1b1f2a;font-weight:700}
.conf{display:inline-block;margin-top:11px;font-size:12px;color:#c026d3;border:1px solid #f0d9f7;background:#fdf4ff;
  padding:3px 11px;border-radius:999px;font-weight:700;letter-spacing:.6px;print-color-adjust:exact;-webkit-print-color-adjust:exact}
.chapter{margin:20px 0;break-inside:avoid;page-break-inside:avoid}
.chapter h2{font-size:19px;font-weight:800;margin:0 0 12px;display:flex;align-items:center;gap:10px}
.chip{display:inline-flex;align-items:center;justify-content:center;width:26px;height:26px;border-radius:8px;flex:none;
  background:linear-gradient(120deg,#2f6df0,#7c4dff,#c026d3);color:#fff;font-size:13px;font-weight:800;
  print-color-adjust:exact;-webkit-print-color-adjust:exact}
h3.sub{font-size:14.5px;font-weight:800;margin:15px 0 7px}
p.lead{font-size:14px;line-height:1.85;margin:6px 0}
.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:12px 0}
.card{border:1px solid #e6e9f2;border-radius:12px;padding:12px 14px;background:#fff;box-shadow:0 1px 2px rgba(20,30,60,.04)}
.card .k{font-size:12px;color:#6b7280;font-weight:600}
.card .v{font-size:26px;font-weight:900;margin-top:4px;line-height:1.2}
.card.hot{border-color:#e9d5ff;background:linear-gradient(120deg,#f5f8ff,#faf5ff);print-color-adjust:exact;-webkit-print-color-adjust:exact}
table{width:100%;border-collapse:collapse;font-size:13px;margin:10px 0}
th,td{border:1px solid #e6e9f2;padding:7px 9px;text-align:left;vertical-align:top;line-height:1.6}
th{background:#f7f8fc;color:#3a4150;font-weight:700;white-space:nowrap;print-color-adjust:exact;-webkit-print-color-adjust:exact}
td.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
tr{break-inside:avoid;page-break-inside:avoid}
thead{display:table-header-group}
.badge{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:700;white-space:nowrap;
  print-color-adjust:exact;-webkit-print-color-adjust:exact}
.sev-low{background:#e7f6ef;color:#12a37a}.sev-medium{background:#fdf3e0;color:#b97e14}
.sev-high{background:#fdeee2;color:#d06a24}.sev-critical{background:#fde8e6;color:#d43f36}
.st-monitoring{background:#eef3ff;color:#2f6df0}.st-responding{background:#fdf3e0;color:#b97e14}
.st-redteamed{background:#f3ecff;color:#7c4dff}.st-resolved{background:#e7f6ef;color:#12a37a}
.tag{display:inline-block;margin-left:8px;padding:2px 9px;border-radius:999px;font-size:11.5px;font-weight:700;
  background:#eef3ff;color:#2f6df0;vertical-align:middle;print-color-adjust:exact;-webkit-print-color-adjust:exact}
.tag.ok{background:#e7f6ef;color:#12a37a}
.quote{border-left:3px solid #7c4dff;background:#faf9ff;padding:9px 12px;margin:9px 0;border-radius:0 10px 10px 0;
  font-size:13px;line-height:1.8;print-color-adjust:exact;-webkit-print-color-adjust:exact}
.quote .ql{color:#1b1f2a}
.quote .ev{display:block;margin-top:6px;font-size:12px;color:#6b7280}
.quote a{color:#2f6df0;text-decoration:none}
.empty{border:1px dashed #e6e9f2;border-radius:12px;padding:15px;color:#6b7280;font-size:13px;background:#fcfcfe}
.recs{list-style:none;counter-reset:r;padding:0;margin:8px 0}
.recs li{counter-increment:r;position:relative;padding:9px 12px 9px 44px;border:1px solid #e6e9f2;border-radius:12px;margin:8px 0}
.recs li::before{content:counter(r);position:absolute;left:12px;top:10px;width:22px;height:22px;border-radius:7px;
  background:linear-gradient(120deg,#2f6df0,#7c4dff,#c026d3);color:#fff;font-size:12px;font-weight:800;
  display:flex;align-items:center;justify-content:center;print-color-adjust:exact;-webkit-print-color-adjust:exact}
.recs li b{font-size:13.5px}
.recs li p{margin:4px 0 0;font-size:13px;line-height:1.75;color:#3a4150}
.two{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin:8px 0}
.col{border:1px solid #e6e9f2;border-radius:12px;padding:11px 13px}
.col-t{font-size:13px;font-weight:800;margin-bottom:6px}
.col ul,.chapter ul{margin:4px 0;padding-left:20px}
.col li,.chapter li{font-size:13px;line-height:1.75;margin:3px 0}
.statement{border:1px solid #e9d5ff;border-left:4px solid #7c4dff;background:linear-gradient(120deg,#fbfcff,#fdf9ff);
  padding:13px 16px;border-radius:0 12px 12px 0;margin:10px 0;print-color-adjust:exact;-webkit-print-color-adjust:exact}
.st-head{font-size:13.5px;font-weight:800;margin-bottom:7px}
.statement p{margin:0;font-size:14.5px;line-height:1.95}
.pending{border:1px dashed #c9cede;border-radius:12px;padding:14px 16px;background:#fcfcfe;margin:10px 0}
.pending b{font-size:13.5px}
.pending p{margin:6px 0 0;font-size:12.5px;color:#6b7280;line-height:1.75}
.foot{margin-top:11px;padding-top:8px;border-top:1px solid #e6e9f2;font-size:11.5px;color:#9aa1b0}
.docfoot{margin-top:26px;border-top:2px solid #e6e9f2;padding-top:10px;font-size:11.5px;color:#9aa1b0;
  display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}
.page-break{break-before:page;page-break-before:always}
@page{size:A4;margin:16mm 14mm}
@media print{
  .no-print{display:none!important}
  .page{max-width:none;margin:0;padding:0}
  .card,.quote,.statement,.recs li{box-shadow:none!important}
  .chapter{break-inside:avoid;page-break-inside:avoid}
  .page-break{break-before:page;page-break-before:always}
  a{color:inherit;text-decoration:none}
  body{font-size:12px}
}
"""


# ---------------- 主渲染入口 ----------------


def render_report_html(rep: Report, org: Organization, intel: dict) -> str:
    """完整自包含 HTML 战报（可直接浏览器打开 / Ctrl+P 另存 PDF）。数据全部来自 rep/intel，不编造。"""
    intel = intel if isinstance(intel, dict) else {}
    s = getattr(rep, "summary", None) or {}
    n = intel.get("total")
    if _i(n) is None:
        n = s.get("total")
    title = str(getattr(rep, "title", "") or "舆情决策战报")
    org_name = str(getattr(org, "name", "") or "未命名组织")
    period = str(getattr(rep, "period", "") or "—")
    created = _fmt_dt(getattr(rep, "created_at", None) or dt.datetime.now(dt.timezone.utc))
    rid = getattr(rep, "id", None)
    cover = (
        '<div class="cover">'
        '<div class="brand grad">舆情雷达</div>'
        '<div class="tagline">企业级知乎口碑监控 · 高管深度战报</div>'
        f'<h1 class="grad">{_esc(title)}</h1>'
        f'<div class="meta"><span>组织：<b>{_esc(org_name)}</b></span>'
        f'<span>报告周期：<b>{_esc(period)}</b></span>'
        f'<span>生成时间：<b>{_esc(created)}</b></span>'
        + (f'<span>报告编号：<b>#R{_esc(rid)}</b></span>' if rid is not None else "")
        + "</div>"
        '<div class="conf">机密 · 仅限内部决策使用</div>'
        "</div>"
    )
    toolbar = ('<div class="toolbar no-print"><span class="muted small">无 JS 时可直接 Ctrl+P 打印</span>'
               '<button class="print" onclick="window.print()">🖨 打印 / 另存 PDF</button></div>')
    chapters = [_s1(rep, intel, n), _s2(intel, n), _s3(intel, n), _s4(intel, n), _s5(intel, n), _s6(intel, n)]
    docfoot = ('<div class="docfoot"><span>舆情雷达 · 企业级知乎口碑监控 SaaS</span>'
               f'<span>机密 · 仅限内部决策使用 · {_esc(created)}</span></div>')
    return (
        '<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
        f"<title>{_esc(org_name)} · {_esc(title)} · 舆情雷达</title>\n"
        f"<style>{_CSS}</style>\n</head>\n<body>\n<div class=\"page\">\n"
        + toolbar + cover + "".join(chapters) + docfoot
        + "\n</div>\n</body>\n</html>\n"
    )


# ---------------- 情报组装（convenience，供路由一键出战报） ----------------


def _supported_kwargs(fn: Any, **kw: Any) -> dict:
    """只传对方签名已支持的可选参数：intelligence 的 ms/dims 是追加的 keyword-only 复用参数，
    同事模块尚未落地（或为旧签名）时自动省略，聚合退回各自取数，战报不会因此整章空掉。"""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(kw)
    return {k: v for k, v in kw.items() if k in params and v is not None}


def build_intel(db: Session, org: Organization, rep: Report) -> dict:
    """调用 intelligence 组装 events/battlecard/voc/kols；每个调用独立 try/except，任一失败空结构兜底。
    另从真实 DB 补充：总提及 / 待处理告警 / 证据元数据 / 事件状态与高危引用兜底。只读，不 commit。
    全组织 Mention 只加载一次（本函数 + 四个聚合共用），dims 分类也只算一次。
    路由可再合并 intel['ammo']（弹药包 dept_plan）与 intel['statement']（压测终版声明）。"""
    intel: dict = {"events": [], "battlecard": {}, "voc": {"defects": [], "requests": []}, "kols": {"lists": {}, "kols": []}}
    try:
        from . import intelligence
    except Exception:                      # 同事模块尚未就绪 / 导入失败 → 全空兜底，战报永远能出
        intelligence = None
    mid_scope = getattr(rep, "monitor_id", None)
    # —— 一次取数：org_mentions 按契约返回本组织全部 Mention（含未分析），与本函数原口径逐字一致 ——
    ms = None
    if intelligence is not None and callable(getattr(intelligence, "org_mentions", None)):
        try:
            ms = list(intelligence.org_mentions(db, org))
        except Exception:
            ms = None
    if ms is None:
        ms = list(db.execute(select(Mention).where(Mention.org_id == org.id)).scalars().all())
    # 四个聚合的口径是「已分析提及」（intelligence._org_mentions）：显式对齐，
    # 传全量会把未分析提及灌进 total/battlecard/voc/kols 的分母。未分析的仍供下方渲染与兜底使用。
    agg_ms = [m for m in ms if m.analyzed]
    dims = None
    if intelligence is not None and callable(getattr(intelligence, "dims_cache", None)):
        try:
            dims = intelligence.dims_cache(agg_ms)   # 关键词维度分类算一次，battlecard/voc 复用（只算聚合真正要用的那批）
        except Exception:
            dims = None
    if intelligence is not None:
        try:
            r = intelligence.crisis_events(db, org, mid_scope,
                                           **_supported_kwargs(intelligence.crisis_events, ms=agg_ms)) or {}
            intel["events"] = _as_list(r.get("events"))
        except Exception:
            intel["events"] = []
        try:
            bc = intelligence.battlecard(db, org, **_supported_kwargs(intelligence.battlecard, ms=agg_ms, dims=dims))
            intel["battlecard"] = bc if isinstance(bc, dict) else {}
        except Exception:
            intel["battlecard"] = {}
        try:
            v = intelligence.voc(db, org, **_supported_kwargs(intelligence.voc, ms=agg_ms, dims=dims)) or {}
            intel["voc"] = {"defects": _as_list(v.get("defects")), "requests": _as_list(v.get("requests"))}
        except Exception:
            intel["voc"] = {"defects": [], "requests": []}
        try:
            k = intelligence.kols(db, org, **_supported_kwargs(intelligence.kols, ms=agg_ms)) or {}
            intel["kols"] = {"lists": k.get("lists") if isinstance(k.get("lists"), dict) else {},
                             "kols": _as_list(k.get("kols"))}
        except Exception:
            intel["kols"] = {"lists": {}, "kols": []}
    # —— 真实 DB 补充（多租户隔离：一律 org_id 过滤；复用上面那一份 ms，不再重复全量加载）——
    scoped = [m for m in ms if not mid_scope or m.monitor_id == mid_scope]
    intel["total"] = len(scoped)
    intel["open_alerts"] = int(db.execute(
        select(func.count(Alert.id)).where(Alert.org_id == org.id, Alert.status == "open")).scalar_one() or 0)
    # 摘要比率兜底：演示种子报告 summary 无比率字段时，从真实 mentions 现算（log2 影响力加权，与 services 同口径）
    w_total = sum(influence_weight(m.upvotes) for m in scoped)
    w_neg = sum(influence_weight(m.upvotes) for m in scoped if m.sentiment == "negative")
    neg_n = sum(1 for m in scoped if m.sentiment == "negative")
    risk_c: dict = {}
    for m in scoped:
        risk_c[m.risk_level] = risk_c.get(m.risk_level, 0) + 1
    intel["stats"] = {"total": len(scoped),
                      "negative_ratio": round(neg_n / len(scoped), 3) if scoped else 0,
                      "weighted_negative_ratio": round(w_neg / w_total, 3) if w_total else 0,
                      "risk": risk_c,
                      "competitor_mentions": sum(1 for m in scoped if m.is_competitor)}
    intel["mention_meta"] = {m.id: {"author": m.author or "", "upvotes": m.upvotes, "url": m.url} for m in ms}
    # 事件处置状态 + 每事件高危原文引用兜底（intelligence 未提供时从 mentions 真实补齐）
    states = {st.event_key: st.status for st in db.execute(
        select(CrisisEventState).where(CrisisEventState.org_id == org.id)).scalars().all()}
    by_key: dict = {}
    for m in ms:
        if m.event_key:
            by_key.setdefault(m.event_key, []).append(m)
    for ev in intel["events"]:
        if not isinstance(ev, dict):
            continue
        key = _pick(ev, "event_key", "key")
        if key and _pick(ev, "status", "state") in (None, ""):
            ev["status"] = states.get(key, "monitoring")
        if key and _pick(ev, "top_quote", "quote", "evidence", "top_mention", "sample") is None and not ev.get("quotes") and not ev.get("top_quotes"):
            cands = [m for m in by_key.get(key, []) if m.sentiment == "negative" or m.risk_level in ("high", "critical")]
            if cands:
                m = max(cands, key=lambda x: x.upvotes or 0)
                ev["top_quote"] = {"text": m.content, "author": m.author, "upvotes": m.upvotes, "mention_id": m.id, "url": m.url}
    # VOC 缺陷引用兜底（缺陷单给出 mention_ids 时按真实 ID 取原文）
    by_id = {m.id: m for m in ms}
    for d in intel["voc"]["defects"]:
        if not isinstance(d, dict) or _pick(d, "quotes", "examples", "evidence", "samples") is not None:
            continue
        qs = []
        for mid in _as_list(d.get("mention_ids") or d.get("ids"))[:5]:
            m = by_id.get(mid) or by_id.get(_i(mid))
            if m:
                qs.append({"text": m.content, "author": m.author, "upvotes": m.upvotes, "mention_id": m.id, "url": m.url})
        if qs:
            d["quotes"] = sorted(qs, key=lambda q: -(q["upvotes"] or 0))[:3]
    return intel
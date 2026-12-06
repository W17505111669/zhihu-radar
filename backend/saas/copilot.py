"""品牌情报副驾驶：全库溯源 RAG（真实检索 + 角标强校验 + 确定性汇总兜底）。

设计要点：
1. 检索范围恒为当前租户全部 mentions（含未分析条目），相关度全部由真实字段算出，无随机、无模板注水。
   取数走两段式：高权重词 SQL LIKE 预筛（LIMIT 2000）∪ 全库影响力 Top 200 → 候选集精排；
   全库统计只取窄列聚合，不整表载入正文。库 ≤200 条时候选集即全库，结果与全扫逐字一致。
2. 有 LLM 时走「编号材料 + 句末角标」的受限生成；服务端正则复核每一个 [#M<id>]，
   不在命中集合内的角标一律删除（保留文字）并计入 stripped_citations；零有效角标则整体降级。
3. 无 LLM / LLM 失败时走确定性汇总引擎：按问题意图选模板，数字与引文全部取自命中提及，绝不空屏。
4. stats 为**全库口径**（total / negative_ratio / weighted_negative_ratio / top_authors），
   命中样本口径另放 hit_* 字段，answer 正文里两者都会显式标注，避免口径混淆。
5. 只读模块：全程不 commit、不写库；演示数据 url 为空时一律返回 None，绝不伪造外链。
"""
from __future__ import annotations

import logging
import re
import time
from collections import Counter
from typing import Optional

from sqlalchemy import String, cast, or_, select
from sqlalchemy.orm import Session

from ..llm import LLMConfig, LLMError, chat_json
from .models import Mention, Monitor, Organization
from .services import influence_weight, _strip, HIDDEN_CRISIS_GAP


def _vt(n):
    """赞同展示口径：缺失 → 「未返回」，0 如实显示 0（绝不把缺失渲染成 0 赞）。"""
    from .quality import votes_text
    return votes_text(n)


logger = logging.getLogger(__name__)

# 上游大模型故障对外统一话术：完整原文（可能含密钥掩码片段/请求 ID）只进 logger
_LLM_DOWN = "AI 服务暂不可用，请稍后重试"

# ---------------- 分词与停用词 ----------------
# 疑问助词/功能词：既整词过滤，也用于切断中文串，避免「我们/什么/一下」这类噪声进入检索
_STOP_WORDS = {
    "的", "了", "吗", "呢", "我们", "你们", "什么", "怎么", "如何", "哪些", "一下", "请", "帮我",
    "为什么", "怎样", "是不是", "有没有", "多少", "是否", "以及", "还有", "请问",
}
_STOP_CHARS = "的了吗呢吧啊呀嘛么"                      # 含这些字的 bigram 直接丢弃
_FUNC_CHARS = "我你他她它们是有和与在就都也很还要把被给对从到不没这那个些什怎如请帮"  # 双功能字 bigram 丢弃

_MAX_TERMS = 40                                        # 长问句截断，控制打分成本
# 停用词整词 + 停用字一起作为切分点：纯疑问句切完为空 → 检索走影响力回落，不产生噪声词
_STOP_SPLIT_RE = re.compile(
    "|".join(sorted((re.escape(w) for w in _STOP_WORDS if len(w) >= 2), key=len, reverse=True))
    + f"|[{_STOP_CHARS}]")

# ---------------- 意图识别 ----------------
_INTENT_TRIGGERS = {
    "aftersales": ("售后", "客服", "理赔", "退款", "退货", "维修", "换新", "问责", "推诿", "赔偿", "保修", "三包"),
    "competitor": ("竞品", "对比", "vs", "输在", "对手", "友商", "竞对", "比较"),
    "kol": ("大v", "大 v", "答主", "博主", "kol", "沟通", "意见领袖", "作者"),
    "demand": ("需求", "建议", "希望", "诉求", "期待", "呼吁", "想要"),
    "defect": ("缺陷", "问题", "投诉", "翻车", "危机", "故障", "负面", "风险", "质量", "炸机", "维权", "虚标"),
}
_INTENT_ORDER = ("aftersales", "competitor", "kol", "demand", "defect")   # 命中数相同时的优先级

_DEMAND_WORDS = ("希望", "建议", "期待", "呼吁", "应该", "能不能", "最好", "想要", "请求", "盼望")
_AFTER_WORDS = ("售后", "客服", "理赔", "退款", "退货", "维修", "换新", "保修", "推诿", "赔偿", "折旧", "工单")
_RISK_BONUS = {"low": 0.0, "medium": 0.8, "high": 2.0, "critical": 3.0}
_SENTI_ZH = {"positive": "正面", "negative": "负面", "neutral": "中性"}
_RISK_ZH = {"low": "低", "medium": "中", "high": "高", "critical": "极高"}

_CITE_RE = re.compile(r"\[#M(\d+)\]")
# 模型常见的角标变体（大小写/空格/漏 #/多 id 合并），先归一化再逐个校验，避免误删真实引用。
# 多 id 写法 [#M12,13] / [#M12,#M999] / [#M12、13] / [#M12/13] 一律展开成连续 [#M<id>]。
# 空白量词一律有界（\s{0,8}）且可选段以非空白字符起头，消除相邻 \s* 造成的平方级回溯。
_CITE_VARIANT_RE = re.compile(
    r"\[\s{0,8}(?:#\s{0,8})?[Mm]\s{0,8}"
    r"(\d+(?:\s{0,8}[,，、/]\s{0,8}(?:#\s{0,8})?(?:[Mm]\s{0,8})?\d+)*)\s{0,8}\]")
_CLAUSE_RE = re.compile(r"(?<=[。！？；\n])")           # 摘引按整句切，避免截断词/版本号


def _clip(t: str, n: int) -> str:
    t = (t or "").strip()
    return t if len(t) <= n else t[:n] + "…"


def _pct(x: float) -> str:
    # 0.1pp 无损格式化；缺失印「—」不补 0。_tone 闸门吃的是比率本身，不受显示格式影响。
    return "—" if x is None else f"{x * 100:.1f}%"


def _topics(m: Mention) -> list[str]:
    ts = getattr(m, "topics", None)
    return [str(t) for t in ts if str(t).strip()] if isinstance(ts, (list, tuple)) else []


def _terms(question: str) -> dict[str, float]:
    """问句 → {词: 权重}。中文按 2-gram 切（另保留 2~6 字实义短语），英文/数字按词切。"""
    q = (question or "").lower()
    out: dict[str, float] = {}

    def put(t: str, w: float):
        if not t or t in _STOP_WORDS:
            return
        if len(t) == 1 and not t.isascii():        # 单个汉字不成词
            return
        out[t] = max(out.get(t, 0.0), w)

    for tok in re.findall(r"[a-z0-9][a-z0-9._+\-]*", q):
        if len(tok) >= 2 or tok.isdigit():
            put(tok, 2.0)                          # 型号/数字（O4、X5、315）辨识度高
    for run in re.findall(r"[一-鿿]+", q):
        for seg in _STOP_SPLIT_RE.split(run):
            if 2 <= len(seg) <= 6:
                put(seg, 2.2)                      # 实义短语，比 bigram 更精准
            for i in range(len(seg) - 1):
                bg = seg[i:i + 2]
                if bg in _STOP_WORDS or any(c in _STOP_CHARS for c in bg):
                    continue
                if all(c in _FUNC_CHARS for c in bg):
                    continue
                put(bg, 1.0)
    if len(out) > _MAX_TERMS:
        out = dict(sorted(out.items(), key=lambda kv: (-kv[1], -len(kv[0])))[:_MAX_TERMS])
    return out


def _intent(question: str) -> str:
    """按触发词命中数选意图，平票按 _INTENT_ORDER；无命中走通用模板。"""
    q = (question or "").lower()
    best, best_n = "general", 0
    for key in _INTENT_ORDER:
        n = sum(q.count(w) for w in _INTENT_TRIGGERS[key])
        if n > best_n:
            best, best_n = key, n
    if best_n == 0 and any(w in q for w in _INTENT_TRIGGERS["defect"]):
        best = "defect"
    return best


def _match_terms(terms: dict[str, float], content: str, title: str = "", topics=None) -> dict[str, int]:
    """词在正文/标题/主题中的加权出现次数：正文 ×1、标题 ×2、主题 ×2（标题与主题更凝练）。"""
    body = (content or "").lower()
    ttl = (title or "").lower()
    tps = " ".join(str(t) for t in (topics or [])).lower()
    out: dict[str, int] = {}
    for t in terms:
        c = body.count(t) + ttl.count(t) * 2 + tps.count(t) * 2
        if c:
            out[t] = c
    return out


def _score(text: str, terms: dict[str, float], *, title: str = "", topics=None, upvotes=0,
           sentiment: str = "neutral", risk_level: str = "low", is_competitor: bool = False,
           authenticity: str = "real_user", intent: str = "general", author_rank: float = 0.0,
           hits: Optional[dict] = None) -> float:
    """纯函数相关度打分（不碰 DB，可独立自测）。

    score = Σ(命中次数 × 词权重) + influence_weight(upvotes) × 0.8 + 意图加成，
    最后按真实性打折：疑似软广 ×0.8、疑似水军 ×0.85（反串是真实负面信号，不打折）。
    author_rank 为该答主在全库影响力中的归一化排名（0~1），由调用方从真实数据算出。
    """
    h = hits if hits is not None else _match_terms(terms, text, title, topics)
    s = sum(cnt * terms.get(t, 1.0) for t, cnt in h.items())
    s += influence_weight(upvotes) * 0.8
    neg_bonus = 2.0 + _RISK_BONUS.get(risk_level, 0.0)
    if intent == "defect":
        if sentiment == "negative":
            s += neg_bonus + 1.0
    elif intent == "aftersales":
        s += 1.6 * sum((text or "").count(w) for w in _AFTER_WORDS)
        if sentiment == "negative":
            s += neg_bonus
    elif intent == "competitor":
        if is_competitor:
            s += 4.0
    elif intent == "kol":
        s += 4.0 * max(0.0, min(1.0, author_rank)) + influence_weight(upvotes) * 0.6
    elif intent == "demand":
        s += 1.5 * sum((text or "").count(w) for w in _DEMAND_WORDS)
    if authenticity == "suspected_ad":
        s *= 0.8
    elif authenticity == "suspected_troll":
        s *= 0.85
    return s


def _author_influence(ms: list[Mention]) -> dict[str, float]:
    """全库答主影响力 = 其所有提及的 influence_weight 之和。"""
    agg: dict[str, float] = {}
    for m in ms:
        a = (m.author or "").strip()
        if a:
            agg[a] = agg.get(a, 0.0) + influence_weight(m.upvotes)
    return agg


def _rank(ms: list[Mention], question: str, limit: int, agg: Optional[dict] = None) -> list[Mention]:
    """纯排序逻辑：打分 → 降序 → 同正文去重 → Top limit；零词命中时回落影响力最高的 limit 条。

    agg 为**全库**答主影响力（两段式检索时由调用方用窄列查询算好传入），
    缺省时按传入的 ms 现算 —— 打分公式与去重口径逐字不变。
    """
    if not ms:
        return []
    limit = max(1, int(limit or 15))
    terms = _terms(question)
    intent = _intent(question)
    agg = _author_influence(ms) if agg is None else agg
    top_inf = max(agg.values()) if agg else 0.0
    scored, any_hit = [], False
    for m in ms:
        h = _match_terms(terms, m.content or "", m.title or "", _topics(m))
        if h:
            any_hit = True
        rank = (agg.get((m.author or "").strip(), 0.0) / top_inf) if top_inf else 0.0
        s = _score(m.content or "", terms, title=m.title or "", topics=_topics(m), upvotes=m.upvotes,
                   sentiment=m.sentiment, risk_level=m.risk_level, is_competitor=bool(m.is_competitor),
                   authenticity=m.authenticity, intent=intent, author_rank=rank, hits=h)
        scored.append((s, influence_weight(m.upvotes), m.id, m))
    if any_hit:
        scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    else:
        scored.sort(key=lambda x: (-x[1], x[2]))     # 无词命中：按影响力回落，保证离线不空屏
    out, seen = [], set()
    for _, _, _, m in scored:
        key = re.sub(r"\s+", "", m.content or "")[:160] or f"__id{m.id}"
        if key in seen:
            continue
        seen.add(key)
        out.append(m)
        if len(out) >= limit:
            break
    return out


# ---------------- 两段式检索：SQL 预筛 → 候选集精排 ----------------
_PREFILTER_TERMS = 5          # 高权重词单独保底查询的个数
_PREFILTER_LIMIT = 2000       # 候选上限，避免大库整表进内存
_PREFILTER_MAX_TERMS = 24     # 参与主预筛的词数上限，界定 SQL 体积
_TERM_KEEP = 300              # 单个高权重词的保底候选数
_INFLUENCE_KEEP = 200         # 候选外影响力 Top-K 并入精排，保住零词命中/低权重命中的高赞证据


def _like_pat(t: str) -> str:
    """LIKE 模式串：转义 \\ % _，避免词里的下划线被当通配符。"""
    return "%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _term_conds(term: str) -> list:
    """一个词的命中面必须与 _match_terms 的打分面一致：content / title / **topics**。

    topics 在打分里是 ×2 权重的最强信号，预筛漏掉它会静默丢掉「正文不含问句词、
    但主题标签正中问题」的关键证据（低赞时连影响力 Top-K 也兜不住）。
    SQLite 下 JSON 列存为 TEXT，cast 成 String 后 LIKE 即可。
    """
    pat = _like_pat(term)
    return [Mention.content.ilike(pat, escape="\\"),
            Mention.title.ilike(pat, escape="\\"),
            cast(Mention.topics, String).ilike(pat, escape="\\")]


def _candidates(db: Session, org: Organization, question: str) -> list[Mention]:
    """第一段：全部词的 content/title/topics LIKE 预筛 ∪ 高权重词保底 ∪ 全库影响力 Top 200。

    库 ≤ _INFLUENCE_KEEP 条时候选集就是全库，精排结果与逐条全扫**逐字一致**（演示库即此情形）。
    问句切完全为停用词时不做 LIKE，直接走影响力回落，与旧行为等价（log2 单调）。
    """
    base = Mention.org_id == org.id
    order = (Mention.upvotes.desc(), Mention.id.asc())
    terms = _terms(question)
    ranked = sorted(terms.items(), key=lambda kv: (-kv[1], -len(kv[0])))[:_PREFILTER_MAX_TERMS]
    by_id: dict[int, Mention] = {}
    if ranked:
        conds = [c for t, _w in ranked for c in _term_conds(t)]
        for m in db.execute(select(Mention).where(base, or_(*conds))
                            .order_by(*order).limit(_PREFILTER_LIMIT)).scalars().all():
            by_id[m.id] = m
        # 高权重词各自保底：高频词的命中不得把稀有高权重词的命中挤出 LIMIT
        for t, _w in ranked[:_PREFILTER_TERMS]:
            for m in db.execute(select(Mention).where(base, or_(*_term_conds(t)))
                                .order_by(*order).limit(_TERM_KEEP)).scalars().all():
                by_id.setdefault(m.id, m)
    for m in db.execute(select(Mention).where(base)
                        .order_by(*order).limit(_INFLUENCE_KEEP)).scalars().all():
        by_id.setdefault(m.id, m)
    return list(by_id.values())


def _lib_rows(db: Session, org: Organization) -> list:
    """全库统计只取 (author, sentiment, upvotes) 三列，绝不把正文 content 拉进内存。"""
    return list(db.execute(select(Mention.author, Mention.sentiment, Mention.upvotes)
                           .where(Mention.org_id == org.id)).all())


def _search(db: Session, org: Organization, question: str, limit: int = 15) -> tuple[list, list]:
    """返回 (命中提及, 全库窄列行)。答主影响力用全库口径，与旧全扫打分完全一致。"""
    rows = _lib_rows(db, org)
    hits = _rank(_candidates(db, org, question), question, limit, agg=_author_influence_rows(rows))
    return hits, rows


def retrieve(db: Session, org: Organization, question: str, limit: int = 15) -> list[Mention]:
    """在当前租户全部 mentions 中做相关度检索，返回 Top limit（同正文去重）。"""
    return _search(db, org, question, limit)[0]


def _rival_names(db: Session, org: Organization) -> list[str]:
    """已配置竞品名（取自本租户 Monitor.competitors）。matched_brand 记的是命中品牌，不能当竞品名用。"""
    out: list[str] = []
    for cs in db.execute(select(Monitor.competitors).where(Monitor.org_id == org.id)).scalars().all():
        if isinstance(cs, (list, tuple)):
            for c in cs:
                c = str(c).strip()
                if c and c not in out:
                    out.append(c)
    return out


# ---------------- 真实统计 ----------------
def _ratios(ms: list[Mention]) -> tuple[float, float, int]:
    """(声量负面占比, 影响力加权负面占比, 负面条数)。"""
    n = len(ms)
    w_tot = w_neg = 0.0
    neg = 0
    for m in ms:
        w = influence_weight(m.upvotes)
        w_tot += w
        if m.sentiment == "negative":
            neg += 1
            w_neg += w
    return (round(neg / n, 3) if n else 0.0, round(w_neg / w_tot, 3) if w_tot else 0.0, neg)


def _author_influence_rows(rows) -> dict[str, float]:
    """与 _author_influence 同口径，但入参是 (author, sentiment, upvotes) 窄列行。"""
    agg: dict[str, float] = {}
    for author, _senti, up in rows:
        a = (author or "").strip()
        if a:
            agg[a] = agg.get(a, 0.0) + influence_weight(up)
    return agg


def _library_stats(rows) -> dict:
    """全库口径统计：入参为 _lib_rows 的三列裸行（不含正文），口径与整实体遍历逐字一致。"""
    n = len(rows)
    neg = 0
    w_tot = w_neg = 0.0
    agg: dict[str, dict] = {}
    for author, senti, up in rows:
        w = influence_weight(up)
        w_tot += w
        if senti == "negative":
            neg += 1
            w_neg += w
        a = (author or "").strip()
        if not a:
            continue
        e = agg.setdefault(a, {"author": a, "influence": 0.0, "posts": 0})
        e["influence"] += w
        e["posts"] += 1
    top = sorted(agg.values(), key=lambda d: (-d["influence"], -d["posts"], d["author"]))[:5]
    for t in top:
        t["influence"] = round(t["influence"], 2)
    return {"negative_ratio": round(neg / n, 3) if n else 0.0,
            "weighted_negative_ratio": round(w_neg / w_tot, 3) if w_tot else 0.0,
            "total": n, "top_authors": top}


def _tone(nr: float, wnr: float, neg: int) -> str:
    """定性结论：先看负面绝对量级，再看声量与影响力的背离，绝不把 90% 负面说成「可控」。"""
    if neg == 0:
        return "命中样本未见负面，口碑平稳"
    if nr >= 0.6:
        return "负面已是命中样本的主流声量，属重大口碑风险"
    if wnr > nr + HIDDEN_CRISIS_GAP:   # 全站唯一口径，简报侧共用同一常量
        return "高赞负面主导传播，属声量小、杀伤大的隐性危机"
    if nr >= 0.3:
        return "负面占比偏高，需重点跟进"
    return "负面可控，按常规节奏跟进"


def _facts(hits: list[Mention], terms: dict) -> dict:
    """命中样本的真实聚合，供确定性模板取数。"""
    nr, wnr, neg = _ratios(hits)
    by_inf = sorted(hits, key=lambda m: (-influence_weight(m.upvotes), m.id))
    topics: Counter = Counter()
    events: Counter = Counter()
    auth: Counter = Counter()
    authors: dict[str, dict] = {}
    for m in hits:
        topics.update(_topics(m))
        if (m.event_key or "").strip():
            events[m.event_key] += 1
        auth[m.authenticity or "real_user"] += 1
        a = (m.author or "").strip() or "匿名用户"
        e = authors.setdefault(a, {"author": a, "influence": 0.0, "posts": 0, "best": m, "ms": []})
        e["influence"] += influence_weight(m.upvotes)
        e["posts"] += 1
        e["ms"].append(m)
        if influence_weight(m.upvotes) > influence_weight(e["best"].upvotes):
            e["best"] = m
    top_authors = sorted(authors.values(), key=lambda d: -d["influence"])
    for d in top_authors:
        d["ms"].sort(key=lambda m: (-influence_weight(m.upvotes), m.id))
    w_sum = sum(d["influence"] for d in top_authors) or 1.0
    return {
        "n": len(hits), "neg": neg, "nr": nr, "wnr": wnr,
        "pos": sum(1 for m in hits if m.sentiment == "positive"),
        "neu": sum(1 for m in hits if m.sentiment == "neutral"),
        "by_inf": by_inf, "topics": topics, "events": events, "auth": auth,
        "authors": top_authors, "w_sum": w_sum,
        "hi": [m for m in by_inf if m.risk_level in ("high", "critical")],
        "comp": [m for m in by_inf if m.is_competitor],
        "ours_neg": [m for m in by_inf if not m.is_competitor and m.sentiment == "negative"],
        "demand": [m for m in by_inf if any(w in (m.content or "") for w in _DEMAND_WORDS)],
        "after": [m for m in by_inf if any(w in (m.content or "") for w in _AFTER_WORDS)],
        "terms": terms,
    }


def _c(m: Mention) -> str:
    return f"[#M{m.id}]"


def _pick(pool: list[Mention], used: set) -> Optional[Mention]:
    """在同一结论的等价证据里优先挑尚未引用过的提及，提升证据覆盖面（不改变结论口径）。"""
    for m in pool:
        if m.id not in used:
            return m
    return pool[0] if pool else None


def _risk_terms(m: Mention) -> tuple:
    """从该提及真实的 risk_reason 里切 bigram，作为摘引聚焦词（不是硬编码情绪词典）。"""
    out: list[str] = []
    for run in re.findall(r"[一-鿿]+", m.risk_reason or ""):
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg not in out and not any(c in _STOP_CHARS for c in bg):
                out.append(bg)
    return tuple(out[:12])


def _snippet(m: Mention, terms: dict, width: int = 34, focus=()) -> str:
    """逐字原文摘引：按整句定位命中最密集处，再取固定宽度的**原文连续切片**。

    起点对齐逗号边界、末尾切在拉丁词/版本号中间时回退，截断处补「…」明示，绝不改写原文用字。
    """
    raw = _strip(m.content or "")
    if not raw:
        return _clip(m.title or "", width)
    parts, off = [], 0
    for p in _CLAUSE_RE.split(raw):
        if p.strip():
            parts.append((p, off))
        off += len(p)
    if not parts:
        return _clip(raw, width)
    foc = tuple(focus) or _risk_terms(m)

    def val(seg: str) -> float:
        low = seg.lower()
        return sum(low.count(t) * w for t, w in terms.items()) + 2.0 * sum(low.count(x) for x in foc)

    seg, base = max(parts, key=lambda kv: val(kv[0]))
    low = seg.lower()
    pos = -1
    for t in sorted(terms, key=lambda t: (-terms[t], -len(t))):
        p = low.find(t)
        if p >= 0:
            pos = p
            break
    start = base
    if pos > width:      # 命中词落在窗口之外才前移，且必须切在句读之后（绝不从词中间起头）
        cuts = [j + 1 for j, ch in enumerate(seg[:pos]) if ch in "，。；、,：:"]
        if cuts and pos - cuts[-1] < width:
            start = base + cuts[-1]
    cut = raw[start:start + width]
    if start + width < len(raw):
        cut = re.sub(r"[A-Za-z0-9._+\-]+$", "", cut).rstrip()      # 不切碎拉丁词/版本号
        # 中文同样不切半句：回退到窗口内最后一个句读，保证摘引读起来是完整短句
        stops = [j for j, ch in enumerate(cut) if ch in "，。；、！？："]
        if stops and stops[-1] >= int(width * 0.55):
            cut = cut[:stops[-1]]
        cut += "…"
    cut = (cut or raw[base:base + width]).strip("。；;，、,:： ")
    return cut


def _topic_line(f: dict, used: set, k: int = 3) -> Optional[str]:
    tops = f["topics"].most_common(k)
    if not tops:
        return None
    txt = "、".join(f"{t}（{c}）" for t, c in tops)
    pool = [m for m in f["by_inf"] if tops[0][0] in _topics(m)] or f["by_inf"]
    m = _pick(pool, used)
    tail = "位列命中样本前三" if len(tops) >= 3 else "是命中样本的主要主题"
    return f"核心议题：{txt} {tail}。{_c(m)}"


def _event_line(f: dict, used: set) -> Optional[str]:
    if not f["events"]:
        return None
    key, cnt = f["events"].most_common(1)[0]
    if cnt < 2:                                    # 单条不成聚集，不谎报「事件聚类」
        return None
    pool = [m for m in f["by_inf"] if m.event_key == key]
    m = _pick(pool, used)
    return f"事件聚集：{key} 聚合 {cnt} 条同源讨论，主导话题「{(_topics(m) or ['未标注'])[0]}」。{_c(m)}"


def _auth_line(f: dict, used: set) -> str:
    a = f["auth"]
    odd = [m for m in f["by_inf"] if m.authenticity in ("suspected_ad", "suspected_troll", "sarcasm")]
    m = _pick(odd or f["by_inf"], used)
    return (f"真实性构成：真实用户 {a.get('real_user', 0)} 条 / 疑似软广 {a.get('suspected_ad', 0)} 条 / "
            f"疑似水军 {a.get('suspected_troll', 0)} 条 / 反串 {a.get('sarcasm', 0)} 条。{_c(m)}")


def _author_line(f: dict, used: set) -> str:
    top = f["authors"][0]
    share = _pct(top["influence"] / f["w_sum"])
    m = _pick(top["ms"], used)
    return f"话语权集中：命中样本来自 {len(f['authors'])} 位答主，@{top['author']} 独占 {share} 影响力。{_c(m)}"


def _span_line(f: dict, used: set) -> Optional[str]:
    ts = [(m.published_at or m.created_at).replace(tzinfo=None) for m in f["by_inf"] if (m.published_at or m.created_at)]
    if len(ts) < 2:
        return None
    lo, hi = min(ts), max(ts)
    days = max(1, (hi - lo).days + 1)
    m = _pick(f["by_inf"], used)
    return f"时间跨度：证据覆盖 {lo.strftime('%m-%d')} 至 {hi.strftime('%m-%d')} 共 {days} 天，非孤立单点。{_c(m)}"


# ---------------- 确定性汇总引擎（无 LLM 时的高质量兜底） ----------------
def _summarize(question: str, hits: list[Mention], lib_stats: dict, terms: dict, intent: str,
               rivals: Optional[list] = None) -> str:
    """按意图选模板，用真实统计拼 200~450 字结构化中文回答；每条要点句末附真实角标。

    lib_stats 为全库口径统计（_library_stats 产出），不再需要把全库实体读进内存。
    """
    if not hits:
        return ("库内无相关证据：当前租户尚未采集到任何知乎提及，无法给出有依据的结论。\n"
                "建议：先在监控页运行一次采集（或导入演示语料），待 mentions 入库后再提问。")
    f = _facts(hits, terms)
    top = f["by_inf"][0]
    n, neg, nr, wnr = f["n"], f["neg"], f["nr"], f["wnr"]
    lib_n = lib_stats["total"]
    lib_nr, lib_wnr = lib_stats["negative_ratio"], lib_stats["weighted_negative_ratio"]
    q = _clip(question, 18)
    up = int(top.upvotes or 0)
    who = top.author or "匿名用户"
    bullets: list[str] = []
    used: set = set()

    def push(line: Optional[str]):
        if line:
            bullets.append(line)
            used.update(int(x) for x in _CITE_RE.findall(line))

    if intent == "defect":
        head = (f"结论：围绕「{q}」命中 {n} 条证据，负面 {neg} 条（{_pct(nr)}），"
                f"影响力加权负面 {_pct(wnr)}，{_tone(nr, wnr, neg)}。{_c(top)}")
        push(head)
        push(f"最高传播风险：@{who} ▲{up} 称「{_snippet(top, terms)}」，风险等级{_RISK_ZH.get(top.risk_level, '低')}。{_c(top)}")
        if f["hi"]:
            h = _pick(f["hi"], used)
            push(f"风险敞口：{len(f['hi'])} 条达 high/critical，例如「{_snippet(h, terms, 28)}」。{_c(h)}")
        push(_event_line(f, used))
        push(_topic_line(f, used))
        push(_auth_line(f, used))
        act = f"建议：24 小时内由官方账号在 ▲{up} 的原问题下给出事实说明与整改时间点，避免高赞帖长期占据首屏。{_c(top)}"

    elif intent == "competitor":
        rivals = rivals or []
        rc: Counter = Counter()
        where: dict[str, list] = {}
        for m in f["by_inf"]:
            blob = f"{m.title or ''} {m.content or ''}"
            for r in rivals:
                k = blob.count(r)
                if k:
                    rc[r] += k
                    where.setdefault(r, []).append(m)
        head = (f"结论：命中 {n} 条对比语境证据，竞品相关 {len(f['comp'])} 条，负面 {neg} 条（{_pct(nr)}）、"
                f"加权负面 {_pct(wnr)}，{_tone(nr, wnr, neg)}。{_c(top)}")
        push(head)
        if rc:
            r, k = rc.most_common(1)[0]
            rm = _pick(where[r], used)
            push(f"被点名最多的对手：{r}（{k} 次），代表性表述「{_snippet(rm, terms, focus=(r,))}」。{_c(rm)}")
        else:
            push(f"命中样本未点名已配置竞品（{'、'.join(rivals) or '未配置'}），对比多为泛指，需补采定向竞品问题。{_c(top)}")
        if f["ours_neg"]:
            o = _pick(f["ours_neg"], used)
            push(f"我方短板：@{o.author or '匿名用户'} ▲{_vt(o.upvotes)} 指出「{_snippet(o, terms)}」。{_c(o)}")
        if f["comp"]:
            c = _pick(f["comp"], used)
            push(f"竞品对照：「{_snippet(c, terms, focus=tuple(rivals))}」——@{c.author or '匿名用户'} ▲{_vt(c.upvotes)}。{_c(c)}")
        push(_topic_line(f, used))
        act = f"建议：在最高赞对比帖下用可复现的实测数据补齐口径（同场景、同参数），把争论从立场拉回事实。{_c(top)}"

    elif intent == "kol":
        head = (f"结论：命中 {n} 条证据，头部 {min(3, len(f['authors']))} 位答主掌握 "
                f"{_pct(sum(d['influence'] for d in f['authors'][:3]) / f['w_sum'])} 的命中影响力，"
                f"最高 ▲{up} 来自 @{who}。{_c(top)}")
        push(head)
        for d in f["authors"][:3]:
            m = d["best"]
            push(f"@{d['author']}：{d['posts']} 条在榜、最高 ▲{_vt(m.upvotes)}，"
                 f"{_SENTI_ZH.get(m.sentiment, '中性')}立场，关注 {'、'.join(_topics(m)[:2]) or '未标注主题'}。{_c(m)}")
        neg_kol = next((d for d in f["authors"] if d["best"].sentiment == "negative"), None)
        if neg_kol:
            m = _pick(neg_kol["ms"], used)
            push(f"沟通优先级：@{neg_kol['author']} 持负面且影响力最高，建议先私下核实事实再公开回应。{_c(m)}")
        act = f"建议：按影响力而非声量排序建立答主沟通清单，先解决 ▲{up} 这条的具体诉求，再谈长期共创。{_c(top)}"

    elif intent == "aftersales":
        head = (f"结论：命中 {n} 条售后相关证据，负面 {neg} 条（{_pct(nr)}）、加权负面 {_pct(wnr)}，"
                f"{len(f['hi'])} 条已达 high/critical，属易升级为集体维权的高危链路。{_c(top)}")
        push(head)
        push(f"争议焦点：@{who} ▲{up} 描述「{_snippet(top, terms, focus=_AFTER_WORDS)}」。{_c(top)}")
        if f["after"]:
            wc: Counter = Counter()
            for m in f["after"]:
                for w in _AFTER_WORDS:
                    if w in (m.content or ""):
                        wc[w] += 1
            hot = "、".join(f"{w}（{c} 条）" for w, c in wc.most_common(3))
            am = _pick(f["after"], used)
            push(f"处理链路：{len(f['after'])} 条提到售后环节，{hot} 是被反复点名的节点。{_c(am)}")
        push(_event_line(f, used))
        push(_topic_line(f, used))
        if f["hi"]:
            h = _pick(f["hi"], used)
            push(f"最高风险：@{h.author or '匿名用户'} ▲{_vt(h.upvotes)}「{_snippet(h, terms, 30, _AFTER_WORDS)}」。{_c(h)}")
        act = f"建议：先给出统一的理赔/换新判定口径与举证清单，再由客服逐单闭环，避免个案回复被截图二次传播。{_c(top)}"

    elif intent == "demand":
        dm = f["demand"]
        head = (f"结论：命中 {n} 条证据，其中 {len(dm)} 条含明确诉求表达，正面 {f['pos']} 条 / 负面 {neg} 条，"
                f"诉求主要来自真实使用场景而非情绪黑稿。{_c(_pick(dm, used) if dm else top)}")
        push(head)
        for m in (dm or f["by_inf"])[:3]:
            push(f"诉求：@{m.author or '匿名用户'} ▲{_vt(m.upvotes)} 提出「{_snippet(m, terms, focus=_DEMAND_WORDS)}」。{_c(m)}")
        push(_topic_line(f, used))
        push(_author_line(f, used))
        act = f"建议：把命中量最高的诉求纳入下一版产品/固件路线图，并在知乎公开排期，把提建议的用户转化为共创者。{_c(top)}"

    else:
        head = (f"结论：围绕「{q}」命中 {n} 条证据（全库 {lib_n} 条），负面 {neg} 条占 {_pct(nr)}，"
                f"影响力加权负面 {_pct(wnr)}，{_tone(nr, wnr, neg)}。{_c(top)}")
        push(head)
        push(f"声量结构：正面 {f['pos']} 条 / 中性 {f['neu']} 条 / 负面 {neg} 条。{_c(_pick(f['by_inf'], used))}")
        push(_topic_line(f, used))
        push(f"最高影响力：@{who} ▲{up} 的长文称「{_snippet(top, terms)}」。{_c(top)}")
        if f["hi"]:
            h = _pick(f["hi"], used)
            push(f"风险敞口：{len(f['hi'])} 条达 high/critical，例如「{_snippet(h, terms, 26)}」。{_c(h)}")
        act = f"建议：以影响力加权口径而非声量口径排优先级，先处置 ▲{up} 的高赞帖，再按主题批量回应长尾。{_c(top)}"

    bullets = bullets[1:]                              # head 已单独出列
    # 要点补足到 3 条：只用真实聚合，绝不注水
    if len(bullets) < 3:
        for extra in (_author_line(f, used), _auth_line(f, used), _span_line(f, used),
                      f"全库对照：库内 {lib_n} 条整体负面 {_pct(lib_nr)}、加权负面 {_pct(lib_wnr)}，本次命中样本负面 {_pct(nr)}。{_c(top)}"):
            if len(bullets) >= 3:
                break
            if extra and extra not in bullets:
                push(extra)

    def render(bs: list[str]) -> str:
        return "\n".join([head] + [f"- {b}" for b in bs] + [act])

    bullets = bullets[:5]
    body = render(bullets)
    # 长度收敛到 200~450 字：过长砍要点（保底 3 条），过短补真实事实行
    while len(body) > 450 and len(bullets) > 3:
        bullets.pop()
        body = render(bullets)
    if len(body) < 200:
        for extra in (_span_line(f, used), _auth_line(f, used), _author_line(f, used),
                      f"全库对照：库内 {lib_n} 条整体负面 {_pct(lib_nr)}、加权负面 {_pct(lib_wnr)}。{_c(top)}"):
            if extra and extra not in body:
                body += "\n- " + extra
            if len(body) >= 200:
                break
    return body


# ---------------- LLM 受限生成 + 角标强校验 ----------------
_COPILOT_SYS = """你是「舆情雷达」品牌情报副驾驶，服务对象是企业公关与产品高管。
铁律：
1. 只依据用户给出的编号材料作答，不得引用材料之外的任何事实、数字、链接或案例。
2. 每一个结论句的句末必须附角标 [#M<id>]，id 必须逐字取自给定材料的编号，禁止编造、拼凑或改写 id。
3. 材料不足以支撑某个结论时，直接写「库内无相关证据」，不要猜测、不要脑补。
4. 中文作答，高管口吻，先结论后依据，200~450 字；必要时用 Markdown 表格做对比；不要复述材料全文。
只输出 JSON：{"answer":"回答正文，可用 \\n 分段与 Markdown 列表/表格"}"""


_AUTH_CN = {"real_user": "真实用户", "suspected_ad": "疑似软广",
            "suspected_troll": "疑似水军", "sarcasm": "反串"}


def _auth_tag(m: Mention) -> str:
    """给模型看的真实性标注。从前只给 sentiment/risk_level，
    模型根本不知道自己在引用一条疑似软广，措辞上无从回避。
    明确写「模型推断非事实认定」，避免模型把判定当既定事实复述。
    """
    a = getattr(m, "authenticity", None) or ""
    if not a:
        return ""
    parts = [_AUTH_CN.get(a, a)]
    r = getattr(m, "ad_ratio", None)
    if isinstance(r, (int, float)):
        parts.append(f"模型估推广占比 {round(r * 100)}%")
    elif getattr(m, "has_ad_component", False):
        parts.append("含推广成分")
    if a != "real_user" or getattr(m, "has_ad_component", False):
        parts.append("模型推断非事实认定")
    return " · " + " / ".join(parts)


def _materials(hits: list[Mention]) -> str:
    return "\n\n".join(
        f"[#M{m.id}] @{(m.author or '匿名用户')} ▲{_vt(m.upvotes)} ({m.sentiment}/{m.risk_level}){_auth_tag(m)}\n"
        f"{_clip(_strip(m.content or ''), 900)}"
        for m in hits
    )


def _llm_answer(question: str, hits: list[Mention], lib_n: int, cfg: LLMConfig) -> str:
    nr, wnr, neg = _ratios(hits)
    user = (f"用户问题：{question}\n"
            f"真实口径：本次检索命中 {len(hits)} 条，负面 {neg} 条（{_pct(nr)}），影响力加权负面 {_pct(wnr)}；"
            f"该租户库内共 {lib_n} 条提及。以上数字可直接引用，不要自行重算。\n\n"
            f"编号材料：\n{_materials(hits)}")
    r = chat_json(_COPILOT_SYS, user, cfg)
    for k in ("answer", "text", "content", "reply", "result"):
        v = r.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    vals = [v.strip() for v in r.values() if isinstance(v, str) and v.strip()]
    if len(vals) == 1:
        return vals[0]
    raise LLMError("模型未返回 answer 正文")


def _sanitize(answer: str, allowed: set) -> tuple[str, list, int]:
    """归一化角标（含多 id 变体展开）→ 删除不在命中集合内的角标（保留文字）→ 按出现顺序收集被真实引用的 id。"""
    text = _CITE_VARIANT_RE.sub(
        lambda mo: "".join(f"[#M{int(i)}]" for i in re.findall(r"\d+", mo.group(1))), answer or "")
    stripped = 0

    def repl(mo):
        nonlocal stripped
        mid = int(mo.group(1))
        if mid in allowed:
            return f"[#M{mid}]"
        stripped += 1
        return ""

    text = _CITE_RE.sub(repl, text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+([，。；、！？\n])", r"\1", text)
    cited: list = []
    for mo in _CITE_RE.finditer(text):
        mid = int(mo.group(1))
        if mid not in cited:
            cited.append(mid)
    return text.strip(), cited, stripped


def _citation(m: Mention) -> dict:
    from .intelligence import post_meta   # 与危机原文卡同口径补 V11 富文本层，避免两套证据结构分叉
    return {"id": m.id, "author": m.author or "匿名用户", "upvotes": int(m.upvotes or 0),
            "title": m.title or "", "content": m.content or "", "url": m.url or None,
            "sentiment": m.sentiment, "risk_level": m.risk_level,
            "topics": _topics(m), "event_key": m.event_key or "", **post_meta(m)}


def ask(db: Session, org: Organization, question: str, cfg: Optional[LLMConfig] = None) -> dict:
    """品牌情报问答主入口：检索全库 → LLM 受限生成（失败自动降级）→ 确定性汇总兜底。

    返回 ok/mode/question/answer/citations/hits/stats/elapsed_ms/stripped_citations/intent。
    citations 只含被 answer 真实引用到的提及，按首次出现顺序去重；无数据时如实返回空列表。
    """
    t0 = time.perf_counter()
    q = (question or "").strip() or "当前品牌口碑整体如何"
    hits, lib_rows = _search(db, org, q, 15)
    terms = _terms(q)
    intent = _intent(q)
    stats = _library_stats(lib_rows)
    h_nr, h_wnr, _ = _ratios(hits)
    stats.update({"hit_total": len(hits), "hit_negative_ratio": h_nr, "hit_weighted_negative_ratio": h_wnr})

    answer, cited_ids, stripped, mode, fallback = "", [], 0, "retrieval", ""
    if cfg is not None and getattr(cfg, "enabled", False) and hits:
        # 取数与统计已全部完成：先结束只读事务归还池连接，再去等 LLM（最长数十秒）。
        # 否则十几个并发提问就能占满 QueuePool，连登录都拿不到连接。
        # expire_on_commit=False，hits 的已加载列在 commit 后仍可读。
        db.commit()
        try:
            raw = _llm_answer(q, hits, stats["total"], cfg)
            answer, cited_ids, stripped = _sanitize(raw, {m.id for m in hits})
            if cited_ids:
                mode = "llm"
            else:
                answer, fallback = "", "llm_ungrounded"      # 零有效角标 = 无接地，整体降级
        except LLMError as e:
            logger.warning("copilot.ask 大模型降级 org=%s：%s", org.id, e)   # 原文只进日志
            fallback = f"llm_error: {_LLM_DOWN}"
        except Exception as e:                               # 兜底：任何异常都不让问答空屏
            logger.warning("copilot.ask 异常降级 org=%s：%s", org.id, e, exc_info=True)
            fallback = f"llm_exception: {type(e).__name__}"
    if mode != "llm":
        answer = _summarize(q, hits, stats, terms, intent, _rival_names(db, org))
        _, cited_ids, _ = _sanitize(answer, {m.id for m in hits})

    by_id = {m.id: m for m in hits}
    citations = [_citation(by_id[i]) for i in cited_ids if i in by_id]
    out = {"ok": True, "mode": mode, "question": q, "answer": answer, "citations": citations,
           "hits": len(hits), "stats": stats, "stripped_citations": stripped, "intent": intent,
           "elapsed_ms": int((time.perf_counter() - t0) * 1000)}
    if fallback:
        out["fallback"] = fallback
    return out


# ---------------- 自测思路（纯函数，不建库、不连 DB） ----------------
# 1) _terms("大疆的图传断连问题严重吗")：应含「图传」「断连」「问题」「严重」，
#    且不含「的」「吗」及任何含停用字的 bigram；英文问句 "O4 vs X5" 应含 o4/x5/vs。
# 2) _intent：售后/竞品/大V/需求/缺陷五类问句各返回对应 key，闲聊问句返回 general。
# 3) _score 纯函数：同一 terms 下，命中词多的 > 命中少的；同命中时高赞 > 低赞；
#    defect 意图下 negative+critical > neutral+low；competitor 意图下 is_competitor=True 更高；
#    suspected_ad 的分数应低于同条件 real_user（0.8 折）。
# 4) _sanitize("[#M1] 好 [#M999] 坏 [#M1]", {1}) → 文本保留「坏」、stripped=1、cited=[1]。
# 5) _rank 传入空列表返回 []；同 content 的两条只保留一条（去重）。
# 6) DB 侧验证用只读连接（sqlite mode=ro）跑 retrieve/ask：citations 的 id 必须全部 ∈ hits、
#    answer 中每个 [#M..] 都能在 citations 找到、摘引须为原文子串、url 为空时不得出现伪造链接。
def _selftest() -> dict:
    """纯函数自测（无 DB、无网络、无副作用）。返回各项断言结果，供交付前手工核验。"""
    r: dict = {}
    t = _terms("大疆的图传断连问题严重吗")
    r["terms_hit"] = all(w in t for w in ("图传", "断连", "问题", "严重"))
    r["terms_stop"] = not any(w in t for w in ("的", "吗", "我们", "什么"))
    r["terms_latin"] = {"o4", "x5"} <= set(_terms("O4 vs X5 谁更强"))
    r["terms_all_stop"] = _terms("的了吗呢我们你们什么怎么如何哪些一下请帮我") == {}
    r["intent"] = [_intent(x) for x in ("售后客服一直推诿怎么办", "和影石对比我们输在哪",
                                       "哪些大V需要沟通", "用户有什么需求和建议", "最近的翻车危机有哪些", "今天天气")]
    base = dict(title="", topics=[], upvotes=0, sentiment="neutral", risk_level="low")
    tm = {"图传": 1.0}
    r["score_more_hits"] = _score("图传图传图传", tm, **base) > _score("图传", tm, **base)
    r["score_upvotes"] = _score("图传", tm, **{**base, "upvotes": 8000}) > _score("图传", tm, **base)
    r["score_defect"] = _score("图传", tm, intent="defect", sentiment="negative", risk_level="critical",
                               upvotes=0) > _score("图传", tm, intent="defect", **base)
    r["score_competitor"] = _score("图传", tm, intent="competitor", is_competitor=True) > _score("图传", tm, intent="competitor")
    r["score_ad_penalty"] = _score("图传", tm, authenticity="suspected_ad", upvotes=100) < _score("图传", tm, upvotes=100)
    txt, cited, stripped = _sanitize("[#M1] 好 [#M999] 坏 [#M1]", {1})
    r["sanitize"] = (txt == "[#M1] 好 坏 [#M1]" and cited == [1] and stripped == 1)
    m1, c1, s1 = _sanitize("结论A[#M12,13]。", {12, 13})
    r["sanitize_multi"] = (m1 == "结论A[#M12][#M13]。" and c1 == [12, 13] and s1 == 0)
    m2, c2, s2 = _sanitize("结论A[#M12,#M999]。", {12})
    r["sanitize_multi_ghost"] = (m2 == "结论A[#M12]。" and c2 == [12] and s2 == 1)
    m3, c3, s3 = _sanitize("结论A[#M12、13]，B[#M12/13]。", {12, 13})
    r["sanitize_multi_sep"] = (c3 == [12, 13] and s3 == 0 and "[#M12][#M13]" in m3)
    r["rank_empty"] = _rank([], "图传", 15) == []
    r["tone_high_neg"] = "重大口碑风险" in _tone(0.93, 0.94, 14)
    return r
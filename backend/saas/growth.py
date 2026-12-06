"""机会雷达增长升级：流量潜力分 + 转化意图判定 + 知乎高赞体长文直出。

设计红线：
- 分数是**可解释的加权公式**（问句形态 / 购前决策词 / 标题长度 / 提纲完整度 / 库内真实热度），
  每一项的分值与命中词都写进 reason，没有随机数、没有写死结果。
- 库内热度与长文素材一律来自 `mentions` 表的真实查询（严格 org_id 隔离），
  无数据时如实返回 0 分热度 / 空素材，绝不编造实测数字。
- 离线兜底是**确定性组装**：逐字截取库内原文做实测论据（quote_grounded 校验），
  缺素材时明确标注「库内暂无该主题实测素材」，只给口径不给假数。
- 本模块全部只读，不写库、不 commit。
"""
from __future__ import annotations

import logging
import math
import re
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..llm import LLMConfig, LLMError, chat_json
from .models import Organization, Monitor, Mention
from .services import influence_weight, quote_grounded, _clamp_score


def _vt(n):
    """赞同展示口径：缺失 → 「未返回」，0 如实显示 0（绝不把缺失渲染成 0 赞）。"""
    from .quality import votes_text
    return votes_text(n)


logger = logging.getLogger(__name__)

# 上游大模型故障对外统一话术：完整原文（可能含密钥掩码片段/请求 ID）只进 logger
_LLM_DOWN = "AI 服务暂不可用，请稍后重试"

# ---------------- 分类学关键词表（只用于判定，不参与编造数字） ----------------
# 问句形态：知乎问句型标题天然吃搜索流量
_Q_WORDS = ["如何", "怎么", "怎样", "值不值", "值得", "推荐", "对比", "为什么",
            "哪个", "哪些", "能不能", "要不要", "有没有", "区别", "好用吗", "是不是"]
# 购前决策词：离转化最近的一类提问
_BUY_WORDS = ["值不值", "值得买", "入手", "选购", "怎么选", "推荐", "预算", "性价比",
              "价格", "降价", "优惠", "新手", "入门", "买", "换机", "下单", "保值"]

# 转化意图词表：(强命中词, 一般命中词)，强命中计 2 分，一般计 1 分
_INTENT_WORDS = {
    "购前咨询": (["值不值", "值得买", "怎么选", "选购", "入手", "预算", "性价比", "新手", "入门", "购前"],
                 ["推荐", "价格", "降价", "优惠", "买", "换机", "下单", "保值", "够用"]),
    "竞品对比": (["对比", "竞品", "哪个好", "谁更", "区别", "差别", "相比", "对标", "vs", "VS"],
                 ["和", "比", "换成", "转投", "隔壁", "同价位"]),
    "售后答疑": (["售后", "理赔", "保修", "维修", "退款", "换新", "召回", "维权", "投诉", "客服"],
                 ["故障", "坏了", "炸机", "拒赔", "折旧", "条款", "举证"]),
    "专业科普": (["原理", "科普", "为什么", "机制", "算法", "实测", "参数", "口径", "技术"],
                 ["如何", "怎么", "固件", "架构", "工程", "指标", "评测"]),
}
_INTENT_ORDER = ["购前咨询", "竞品对比", "售后答疑", "专业科普", "泛讨论"]
_INTENT_BADGE = {
    "购前咨询": "购前咨询 · 离转化最近",
    "竞品对比": "竞品对比 · 攻防要地",
    "售后答疑": "售后答疑 · 止损优先",
    "专业科普": "专业科普 · 建立权威",
    "泛讨论": "泛讨论 · 破圈曝光",
}

# 维度口径骨架：只描述「怎么测」，不含任何具体数值
_DIM_GUIDE = [
    (("画质", "夜景", "传感器", "样片", "色彩", "宽容度"), "画质先看底与光圈，再看同光照下的原片纯净度，别只看厂商精修样片"),
    (("续航", "电池", "充电", "掉电"), "续航要分清标称、悬停与匀速前飞三种口径，按自己最常用的那种打折"),
    (("抗风", "阵风", "姿态"), "抗风看等级对应的风速区间，更要看阵风之后的姿态恢复速度"),
    (("图传", "信号", "延迟", "断连", "遥控"), "图传看实测可用距离与遮挡后的重连时间，空旷拉距值不能直接套进城市"),
    (("防抖", "云台", "果冻", "稳定"), "防抖看高频细碎震动与地平线保持，慢摇画面看不出真实差距"),
    (("智驾", "接管", "误刹", "泊车", "NOA", "NGP"), "智驾看固定路线的接管次数与误刹率，单次惊艳视频不构成结论"),
    (("价格", "预算", "性价比", "降价", "保值"), "价格看同配置落地口径与保值率，别拿不同配置的裸车价直接对比"),
    (("售后", "理赔", "保修", "维修", "换新", "客服"), "售后看举证要求、折旧口径与处理时长，条款细则比宣传页更重要"),
    (("重量", "便携", "登记", "合规", "限飞"), "重量与合规先查当地登记与限飞要求，越过阈值会直接改变使用成本"),
    (("性能", "算力", "芯片", "流畅", "卡顿", "适配"), "性能看长时间负载下的稳定表现与适配覆盖率，跑分只是起点"),
    (("发热", "过热", "温度", "防水", "耐用"), "发热看连续工作多久降规格，短时不烫不代表长时间稳定"),
]

# 补齐句池：纯方法论，不含数字、不含品牌承诺，用于把正文撑到 400 字下限
_PAD = [
    "判断这类问题，先把使用场景写清楚，再倒推需要哪些参数档位，顺序反了就容易被参数表带偏。",
    "看评测优先看测试条件能不能复现：同一光照、同一路线、同一版本，比较才有意义。",
    "官方标称值通常取自理想工况，日常使用要按自己的真实条件打折，这是口径问题而不是产品好坏问题。",
    "预算优先花在你每天都会用到的能力上，为偶发场景买单往往不划算。",
    "下单前把售后条款、保障范围与举证要求逐条看完，比事后争论责任归属更省时间。",
    "条件允许就线下体验一次再决定，重点验证你最在意的那一项，而不是听别人下的结论。",
    "同一项能力在不同批次、不同固件上会有差异，看到结论先确认对方用的是哪个版本。",
    "把预算、使用频率、可接受的妥协三条列出来，选择通常会自己收敛到一两个候选。",
    "评论区欢迎补充你的实际使用条件，样本越多，结论越接近真实分布。",
    "如果只能记住一句话：先确定场景边界，再谈参数高低，最后才谈价格。",
]

_DEMO_MARK = re.compile(r"^[（(]演示[)）]\s*")
_CJK_RUN = re.compile(r"[一-鿿]{2,}")
_LATIN_PHRASE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]*(?:[ \-][A-Za-z0-9.]+){0,2}")
_STOP_CHARS = "怎如为什哪些个吗呢啊吧的了是不没有该会能可要"
_VER_RE = re.compile(r"v\d{2}\.\d{2}\.\d{4}|[A-Z]{2,6}\s?\d+\.\d+(?:\.\d+)*|HarmonyOS(?:\s?NEXT)?|\d+\.\d+\.\d+")
_NUM_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:分钟|小时|公里|千米|米|厘米|毫米|英寸|克|千克|帧|档|次|度|元|块|条|天|周|秒|毫秒"
    r"|ms|Mbps|Gbps|TOPS|GHz|MHz|Hz|Wh|mAh|W|K|p|%|％)")
_SENT = re.compile(r"[^。！？；\n]+[。！？；]?")
# LLM 草稿里的引号片段（用于反查真实出处，绝不复用确定性路径的引用）
_QUOTE_RE = re.compile(r"[「『“\"]([^「」『』“”\"\n]{4,160})[」』”\"]")
# 场景边界句必须同时含「工况词 + 转折词」，避免把竞品对比句误当边界
_SCENE_WORDS = ("场景", "环境", "条件", "工况", "开阔", "城市", "夜", "逆光", "雨", "高温", "低温",
                "满载", "干扰", "遮挡", "局限", "极限", "高原", "室内", "水下", "高速", "郊区")
_CONTRAST_WORDS = ("但", "当然", "不过", "别", "如果", "不是", "差距", "差一档", "反过来")

STRUCTURE = ["先给结论", "实测参数", "场景边界", "选购建议"]
_NOTICE_DB = "（演示生成 · 素材取自本地演示智库）"
# V14：「演示生成」原来说的是**没接大模型走确定性模板**，与素材是否虚构无关。
# 原判据只看「库里有证据」，于是真实语料组织生成的长文也被盖上「素材取自本地演示智库」——反向误标。
_NOTICE_REAL = "（演示生成 · 素材取自真实采集语料）"
_NOTICE_MIX = "（演示生成 · 素材含离线演示与真实采集，逐条来源见引用）"
_NOTICE_NODB = "（演示生成 · 未接入智库，实测口径以官方数据为准）"
_NOTICE_EMPTY = "（演示生成 · 库内暂无该主题实测素材）"

# 正文字数口径：去除空白后的字符数；同时约束原始长度，保证两种口径都落在 400~600
_LO, _HI, _RAW_MAX = 425, 545, 590


def _n(t: str) -> int:
    return len(re.sub(r"\s+", "", t or ""))


def _sents(p: str) -> list[str]:
    return [s for s in _SENT.findall(p or "") if s.strip()]


# ---------------- 真实库内数据（严格租户隔离，只读） ----------------
def _load(db: Optional[Session], org: Optional[Organization]) -> tuple[list, list[str]]:
    """取本组织全部提及与监控品牌；任何异常都降级为空库，绝不抛。"""
    if db is None or org is None:
        return [], []
    try:
        ms = list(db.execute(select(Mention).where(Mention.org_id == org.id)).scalars().all())
        mons = db.execute(select(Monitor).where(Monitor.org_id == org.id)).scalars().all()
        return ms, [m.brand for m in mons if m.brand]
    except Exception:
        return [], []


def _tokens(opp: dict, brands: list[str]) -> list[tuple[str, int]]:
    """从标题/角度/提纲抽取检索词：机型短语权重 3，三字以上中文 2，双字 1。
    剔除品牌名与疑问停用词，避免「品牌命中全库」把热度分刷满。"""
    text = " ".join([str(opp.get("title") or ""), str(opp.get("angle") or ""),
                     " ".join(str(x) for x in (opp.get("outline") or []))])
    text = _DEMO_MARK.sub("", text)
    out: dict[str, int] = {}
    for ph in _LATIN_PHRASE.findall(text):
        ph = ph.strip()
        if len(ph) >= 2 and not _VER_RE.fullmatch(ph):
            out[re.sub(r"\s+", "", ph).lower()] = 3
    for run in _CJK_RUN.findall(text):
        for size in (4, 3, 2):
            for i in range(len(run) - size + 1):
                g = run[i:i + size]
                if any(c in _STOP_CHARS for c in g):
                    continue
                if any(g in b or b in g for b in brands if b):
                    continue
                out[g] = max(out.get(g, 0), 2 if size >= 3 else 1)
    # 长词优先、权重优先，截断到 30 个控制匹配成本
    return sorted(out.items(), key=lambda kv: (-kv[1], -len(kv[0])))[:30]


def _related(ms: list, tokens: list[tuple[str, int]]) -> list[tuple]:
    """返回 [(mention, 命中权重)]，权重 ≥2 才算同主题；按命中权重与影响力降序。"""
    rel = []
    for m in ms:
        hay = re.sub(r"\s+", "", f"{m.title or ''} {' '.join(m.topics or [])} {m.content or ''}").lower()
        hit = sum(w for tok, w in tokens if tok and tok in hay)
        if hit >= 2:
            rel.append((m, hit))
    rel.sort(key=lambda x: (-x[1], -influence_weight(x[0].upvotes)))
    return rel


def _heat(rel: list[tuple]) -> tuple[int, int, float]:
    """库内真实热度：条数 + 影响力加权热度 + 折算分（上限 20）。"""
    n = len(rel)
    w = sum(influence_weight(m.upvotes) for m, _ in rel)
    pts = min(20, int(round(2.2 * math.log2(n + 1) + 0.9 * math.log2(w + 1)))) if n else 0
    return n, pts, round(w, 1)


# ---------------- 1) 流量潜力分 + 转化意图 ----------------
def _intent(text: str) -> str:
    best, best_s = "泛讨论", 0
    for name in _INTENT_ORDER[:-1]:
        strong, weak = _INTENT_WORDS[name]
        s = 2 * sum(1 for w in strong if w in text) + sum(1 for w in weak if w in text)
        if s > best_s:
            best, best_s = name, s
    return best


def _score(opp: dict, ms: list, brands: list[str], has_db: bool) -> dict:
    opp = opp if isinstance(opp, dict) else {}
    title = _DEMO_MARK.sub("", str(opp.get("title") or "")).strip()
    outline = [x for x in (opp.get("outline") or []) if str(x).strip()]
    text = f"{title} {opp.get('angle') or ''} {' '.join(str(x) for x in outline)}"

    q_hits = [w for w in _Q_WORDS if w in title]
    q_pts = min(24, 14 + 5 * (len(q_hits) - 1)) if q_hits else 0
    if "？" in title or "?" in title:
        q_pts = min(28, q_pts + 4)
    d_hits = [w for w in _BUY_WORDS if w in text]
    d_pts = min(24, 9 * len(d_hits))
    L = len(title)
    l_pts = 14 if 10 <= L <= 32 else (9 if 8 <= L <= 40 else (5 if 6 <= L <= 50 else 2))
    o_pts = min(14, 5 * len(outline))

    n, h_pts, w = 0, 0, 0.0
    if has_db:
        n, h_pts, w = _heat(_related(ms, _tokens(opp, brands)))
    total = _clamp_score(q_pts + d_pts + l_pts + o_pts + h_pts)

    intent = _intent(text)
    # V25n：原来把「测量」和「得分」用 + 混排，帧内出现「命中「无」+4」「837.9+20 → 76 分」
    # 这种照字面读自相矛盾的算式。每段一律「测量 → +N 分」，末尾单列合计。
    # 命中词只印前 3 个但分值按全量算，超出时补印真实命中数，避免读者对不上账。
    qmark = "（含问号 +4）" if ("？" in title or "?" in title) else ""
    q_more = f"（共 {len(q_hits)} 个）" if len(q_hits) > 3 else ""
    d_more = f"（共 {len(d_hits)} 个）" if len(d_hits) > 3 else ""
    heat = (f"；库内同主题 {n} 条 · 加权热度 {w} → +{h_pts} 分（折算上限 20）"
            if has_db else "；未接入智库，热度 +0 分")
    reason = (f"问句命中「{'/'.join(q_hits[:3]) or '无'}」{q_more}{qmark} → +{q_pts} 分，"
              f"购前词「{'/'.join(d_hits[:3]) or '无'}」{d_more} → +{d_pts} 分，"
              f"标题 {L} 字 → +{l_pts} 分，提纲 {len(outline)} 点 → +{o_pts} 分"
              + heat + f" ｜ 合计 {total} 分")
    return {"traffic_score": total, "intent": intent, "intent_badge": _INTENT_BADGE[intent], "reason": reason}


def score_opportunity(opp: dict, db: Optional[Session] = None, org: Optional[Organization] = None) -> dict:
    """单条机会打分：加权公式 28(问句) + 24(购前词) + 14(标题长度) + 14(提纲) + 20(库内真实热度)。"""
    ms, brands = _load(db, org)
    return _score(opp, ms, brands, db is not None and org is not None)


def enrich(items: list[dict], db: Optional[Session] = None, org: Optional[Organization] = None) -> list[dict]:
    """批量补齐分数字段（拷贝入参，不改原对象），按流量潜力降序。库只查一次。"""
    ms, brands = _load(db, org)
    has_db = db is not None and org is not None
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        row = dict(it)
        row.update(_score(it, ms, brands, has_db))
        out.append(row)
    out.sort(key=lambda r: -r["traffic_score"])
    return out


# ---------------- 素材抽取：机型 / 版本 / 逐字实测句 ----------------
def _subject(title: str) -> str:
    t = _DEMO_MARK.sub("", (title or "").strip())
    cut = len(t)
    for w in ("值不值", "怎么选", "怎么样", "如何", "为什么", "能不能", "要不要", "哪些", "哪个",
              "值得", "好不好", "谁更", "谁强", "哪家", "到底"):
        p = t.find(w)
        if p > 0:
            cut = min(cut, p)
    t = t[:cut].rstrip(" 　？?，,、的看选择买用")
    t = t or (title or "这个问题").strip("？? ")
    t = t[:40]      # 主语长度硬上限：超长标题不得把整条标题塞进正文首句，撑破 400~600 字约束
    return t + " " if re.search(r"[A-Za-z0-9]$", t) else t   # 拉丁机型名后补空格，中英不粘连


def _materials(rel: list[tuple]) -> dict:
    """从相关提及里抽机型/版本与逐字实测句；句子必须是原文子串（quote_grounded 校验）。
    实测句按「一条提及先出一句」轮转挑选，避免同一答主刷屏。"""
    top = [m for m, _ in rel[:8]]
    valid = {m.id: (m.content or "") for m in top}
    models, vers, bound = [], [], []
    cand: list[list[dict]] = []
    seen: set[str] = set()
    for m in top:
        body = m.content or ""
        for v in _VER_RE.findall(body):
            v = v.strip()
            if v and v not in vers:
                vers.append(v)
        for ph in _LATIN_PHRASE.findall(_VER_RE.sub(" ", body)):   # 先屏蔽版本号，避免「G6 XOS 5.4.0」粘成一个机型
            ph = ph.strip()
            if len(ph) >= 2 and re.search(r"[A-Za-z]", ph) and re.search(r"\d", ph) \
                    and ph not in models and ph not in vers:
                models.append(ph)
        mine = []
        for s in _sents(body):
            s = s.strip()
            if not (14 <= _n(s) <= 58) or not quote_grounded(s, m.id, valid):
                continue
            row = {"quote": s.rstrip("。；"), "author": m.author or "匿名用户",
                   "upvotes": int(m.upvotes or 0), "upvotes_text": _vt(m.upvotes), "mention_id": m.id}
            key = re.sub(r"\s+", "", s)
            if _NUM_RE.search(s) and key not in seen and len(mine) < 2:
                seen.add(key); mine.append(row)
            elif not bound and m.sentiment in ("negative", "neutral") \
                    and any(w in s for w in _SCENE_WORDS) and any(w in s for w in _CONTRAST_WORDS):
                bound.append(row)
        if mine:
            cand.append(mine)
    evid = [c[i] for i in range(2) for c in cand if len(c) > i][:3]   # 轮转：先各出一条再补第二条
    return {"models": models[:5], "versions": vers[:3], "evidence": evid, "boundary": bound[:1]}


def _dim_guides(outline: list[str]) -> list[str]:
    out = []
    for p in outline[:3]:
        p = str(p).strip()
        g = next((txt for keys, txt in _DIM_GUIDE if any(k in p for k in keys)), None)
        out.append(g or f"「{p}」这一项先固定测试条件，再看同条件下的对照数据")
    return out or ["先固定测试条件，再看同条件下的对照数据"]


def _fit(paras: list[str], lo: int, hi: int) -> str:
    """把正文裁/补到 [lo, hi] 非空白字符，且原始长度 ≤ _RAW_MAX；按句裁剪，不腰斩句子。"""
    paras = [p for p in paras if p and p.strip()] or ["库内暂无该主题实测素材，以下仅提供判断口径。"]
    join = lambda: "\n\n".join(paras)  # noqa: E731
    while paras and (_n(join()) > hi or len(join()) > _RAW_MAX):
        ss = _sents(paras[-1])
        if len(ss) > 1:
            paras[-1] = "".join(ss[:-1])
        elif len(paras) > 1:
            paras.pop()
        else:
            # 只剩一段且只有一句：不能直接 break（会带着超长正文退出），按子句边界兜底硬裁。
            # 裁点只在 seg[:hi] 内找，保证退出时恒有 _n(join()) <= hi 且 len(join()) <= _RAW_MAX。
            head = paras[-1][:hi]
            k = max(head.rfind("。"), head.rfind("；"), head.rfind("，"))
            paras[-1] = head[:k + 1] if k >= hi // 2 else head[:hi - 1] + "。"
            break
    i = 0
    while _n(join()) < lo and i < len(_PAD):
        if _PAD[i] not in join():
            paras[-1] = paras[-1] + _PAD[i]
        i += 1
    return join()


def _compose(opp: dict, rel: list[tuple], notice: str = "") -> tuple[str, list, dict]:
    """四段式确定性组装：先给结论 → 实测参数 → 场景边界 → 选购建议。
    notice 留空时按素材真实情况自动选择，绝不谎称有素材。"""
    title = str(opp.get("title") or "").strip()
    subject = _subject(title)
    outline = [str(x).strip() for x in (opp.get("outline") or []) if str(x).strip()][:4]
    mat = _materials(rel) if rel else {"models": [], "versions": [], "evidence": [], "boundary": []}
    ev, bd = mat["evidence"], mat["boundary"]
    n = len(rel)
    if not notice:
        if not ev:
            notice = _NOTICE_EMPTY
        else:
            from .quality import is_demo_row
            # rel 的元素是 `_related` 返回的 (mention, hit) 元组——必须取 [0]。
            # 整个元组传进 is_demo_row 会恒判「非演示」，把纯虚构素材标成真实采集。
            _d = sum(1 for x in rel if is_demo_row(x[0]))
            notice = _NOTICE_DB if _d == len(rel) else (_NOTICE_REAL if _d == 0 else _NOTICE_MIX)
    mat["notice"] = notice
    gap = "库内暂无该主题实测素材" if not n else f"库内 {n} 条相关长文里没有可直接引用的实测数字"

    # 段一：先给结论
    if ev:
        tag = "、".join(mat["models"][:3] + mat["versions"][:2])
        p1 = (f"先给结论：{subject}的关键不是参数表谁更长，而是你的使用场景落在哪一档。"
              f"把库内 {n} 条相关长文逐条读完，正反两边的分歧几乎都来自测试条件不同，而不是产品忽好忽坏。"
              + (f"下文涉及的机型与版本：{tag}。" if tag else ""))
    else:
        p1 = (f"先给结论：{subject}值不值，取决于你把哪一头放在第一位——便携与合规，还是上限与余量。"
              f"{gap}，下面只给可复现的判断口径，不给未经核实的数字。")

    # 段二：实测参数（逐字原文，条件随句给出）
    if ev:
        parts = [f"「{e['author']}」（赞同 {e.get('upvotes_text', e['upvotes'])}）记录：{e['quote']}" for e in ev]
        p2 = "实测参数，几条可核对的口径：" + "；".join(parts) + "。这些数字都绑定各自的测试条件，脱离条件比大小没有意义。"
    else:
        p2 = ("实测参数这段先给口径不给数：" + "；".join(_dim_guides(outline))
              + f"。{gap}，具体数值请以官方实测与你自己的复测为准。")

    # 段三：场景边界
    if bd:
        p3 = (f"场景边界：{bd[0]['quote']}。同一条结论换个环境就可能反过来，"
              f"先问清楚别人在什么条件下测的，再决定要不要照抄。")
    else:
        p3 = ("场景边界：任何设备都有设计工况，开阔与复杂、白天与夜间、标载与满载，表现可以差出一档。"
              "把别人的测试条件默认成自己的使用条件，是最常见的误判。")

    # 段四：克制的选购建议
    focus = "、".join(outline[:3]) if outline else "你最在意的两三项能力"
    p4 = (f"选购建议克制一点：先定场景再定预算，按{focus}的顺序逐项验证；能线下试就先试，"
          f"官方渠道购买并留好凭证，售后与保障条款逐条看清。不建议为用不上的规格加价，也不建议凭一条极端评测下结论。")

    body = _fit([p1, p2, p3, p4], _LO - _n(notice), _HI - _n(notice))
    return body + "\n\n" + notice, [e["mention_id"] for e in ev] + [b["mention_id"] for b in bd], mat


def _tips(opp: dict, sc: dict, rel: list[tuple], grounded: int, used: int,
          extra: str = "", unit: str = "段论据") -> list[str]:
    tips = [f"流量潜力 {sc['traffic_score']} 分 · {sc['intent']}，建议 24 小时内首发抢占前三楼。"]
    if used:
        top = max((int(m.upvotes or 0) for m, _ in rel), default=0)
        tips.append(f"正文 {grounded}/{used} {unit}可在库内原文中逐字核对（相关长文 {len(rel)} 条，最高赞同 {top}）。")
    else:
        tips.append("库内暂无该主题实测素材，发布前请补入官方实测数据，不要凭空填数。")
    tips.append("发布前先走红蓝对抗压测，重点检查场景边界段会不会被断章取义。")
    if sc["intent"] == "购前咨询":
        tips.append("结尾只留一句克制的选购建议，不放购买链接，避免被判软广。")
    if not (opp.get("url") or "").strip():
        tips.append("该机会未提供真实链接，切勿伪造知乎外链，上线前替换为真实问题地址。")
    if extra:
        tips.append(extra)
    return tips[:5]


_DRAFT_SYS = """你是品牌官方知乎答主，写「知乎高赞体」专业科普长文回答。
结构严格四段，段间空行，不要小标题、不要编号、不要 Markdown：
开门见山给结论 → 具体参数与实测口径 → 适用与不适用场景 → 克制的选购建议。
铁律：不得硬广（不劝购、不放链接、不喊口号）；不得编造未提供的实测数字，所有数值只能逐字来自给定素材；
素材没有覆盖的地方只写测试口径与判断方法，明确说明数据待补；中文表达，正文 400~600 字。
只输出 JSON：{"draft":"回答正文","tips":["发布注意事项1","2"]}"""


def _pack(opp: dict, sc: dict, draft: str, demo: bool, notice: str,
          sources: list, tips: list[str]) -> dict:
    return {"ok": True, "demo": demo, "title": str(opp.get("title") or ""), "draft": draft,
            "chars": len(draft), "traffic_score": sc["traffic_score"], "intent": sc["intent"],
            "intent_badge": sc["intent_badge"], "structure": list(STRUCTURE), "tips": tips,
            "sources": list(dict.fromkeys(sources)), "notice": notice}


def _num_grounding(draft: str, facts: str) -> tuple[int, int, int]:
    """数字接地双闸门（只做整 token / 整组合比对，绝不做子串包含）：

    ① 整 token：'3' 不再因为素材里有 'Air 3' 就被判已核对；
    ② (数值,单位) 组合：'3 小时' / '12 毫秒' 这类素材根本没给的实测规格一律计入未接地。
    返回 (已逐字核对数, 数字口径总数, 未接地数)，恒有 0 <= 已核对 <= 总数。
    """
    d = re.sub(r"\s+", "", draft or "")
    s = re.sub(r"\s+", "", facts or "")
    nums = re.findall(r"\d+(?:\.\d+)*", d)
    src_nums = set(re.findall(r"\d+(?:\.\d+)*", s))
    tok_bad = [x for x in nums if x not in src_nums]
    src_units = set(_NUM_RE.findall(s))
    unit_bad = [x for x in _NUM_RE.findall(d) if x not in src_units]
    bad = len(tok_bad) + len(unit_bad)
    used = len(nums) + len(unit_bad)
    return used - bad, used, bad


def _llm_sources(draft: str, rel: list[tuple]) -> list:
    """按 LLM 草稿里**实际逐字引用**的引号片段反查来源提及（quote_grounded 校验）。
    一处都查不到就返回 []，绝不复用确定性 _compose 的 src_ids —— 那不是本草稿的出处。"""
    frags = [q.strip() for q in _QUOTE_RE.findall(draft or "") if q.strip()]
    if not frags or not rel:
        return []
    valid = {m.id: (m.content or "") for m, _ in rel}
    out: list = []
    for q in frags:
        mid = next((i for i in valid if quote_grounded(q, i, valid)), None)
        if mid is not None and mid not in out:
            out.append(mid)
    return out


def draft_answer(db: Optional[Session], org: Optional[Organization], opp: dict, cfg: Optional[LLMConfig] = None) -> dict:
    """直出 400~600 字知乎长文回答：有 LLM 真生成（失败降级），无 LLM 走库内素材确定性组装。绝不抛异常。"""
    opp = opp if isinstance(opp, dict) else {}
    ms, brands = _load(db, org)
    has_db = db is not None and org is not None
    sc = _score(opp, ms, brands, has_db)
    rel = _related(ms, _tokens(opp, brands)) if ms else []

    # 先备妥确定性版本：LLM 任何失败都能无缝降级
    local, src_ids, mat = _compose(opp, rel)
    notice = mat["notice"]
    valid = {m.id: (m.content or "") for m, _ in rel}
    grounded = sum(1 for i in src_ids if i in valid)

    if cfg is not None and getattr(cfg, "enabled", False):
        facts = _facts_card(mat, rel)
        user = (f"问题标题：{opp.get('title') or ''}\n切入角度：{opp.get('angle') or ''}\n"
                f"提纲：{opp.get('outline') or []}\n流量潜力：{sc['traffic_score']} 分 · {sc['intent']}\n"
                f"库内相关长文 {len(rel)} 条，可用真实素材：\n{facts}")
        try:
            r = chat_json(_DRAFT_SYS, user, cfg)
            draft = str(r.get("draft") or "").strip()
            if _n(draft) >= 120:
                paras = [p.strip() for p in re.split(r"\n\s*\n", draft) if p.strip()] or _sents(draft)
                draft = _fit(paras, _LO - _n(notice), _HI - _n(notice)) + "\n\n" + notice
                ok_n, used_n, bad_n = _num_grounding(draft, facts)
                extra = f"检测到 {bad_n} 处数字未在库内素材中出现，发布前需人工核对。" if bad_n else ""
                tips = _tips(opp, sc, rel, ok_n, used_n, extra, unit="处数字")
                return _pack(opp, sc, draft, False, notice, _llm_sources(draft, rel), tips)
        except LLMError as e:
            logger.warning("growth.draft_answer 大模型降级 org=%s：%s", getattr(org, "id", None), e)
            return _pack(opp, sc, local, True, notice, src_ids,
                         _tips(opp, sc, rel, grounded, len(src_ids), f"{_LLM_DOWN}；本次已降级为本地确定性生成。"))
        except Exception as e:
            logger.warning("growth.draft_answer 异常降级 org=%s：%s", getattr(org, "id", None), e, exc_info=True)
    return _pack(opp, sc, local, True, notice, src_ids, _tips(opp, sc, rel, grounded, len(src_ids)))


def _facts_card(mat: dict, rel: list[tuple]) -> str:
    """喂给大模型的事实卡：只有库内真实原文与统计，没有任何虚构数值。"""
    lines = [f"机型：{'、'.join(mat['models']) or '（无）'}",
             f"固件/系统版本：{'、'.join(mat['versions']) or '（无）'}"]
    for e in mat["evidence"]:
        lines.append(f"实测原话（{e['author']}，赞同 {e['upvotes']}）：{e['quote']}")
    for b in mat["boundary"]:
        lines.append(f"边界原话（{b['author']}，赞同 {b['upvotes']}）：{b['quote']}")
    if rel:
        neg = sum(1 for m, _ in rel if m.sentiment == "negative")
        lines.append(f"相关长文 {len(rel)} 条，其中负面 {neg} 条。")
    else:
        lines.append("库内暂无该主题实测素材：只写口径与方法，不得给出任何具体数值。")
    return "\n".join(lines)


def draft_demo(opp: dict) -> dict:
    """无 db 场景的演示版本：同样四段式、同样 400~600 字，只给口径不给假数。"""
    opp = opp if isinstance(opp, dict) else {}
    sc = _score(opp, [], [], False)
    draft, src_ids, _ = _compose(opp, [], _NOTICE_NODB)
    return _pack(opp, sc, draft, True, _NOTICE_NODB, src_ids, _tips(opp, sc, [], 0, 0))


# ---------------- 自测思路（不建库、不起服务、不跑 pytest） ----------------
# 1) 纯函数层：score_opportunity / draft_demo 不传 db，验证加权公式各项与 reason 一致、
#    intent 判定命中词表、draft_demo 的 chars ∈ [400,600] 且 len(draft) 也 ∈ [400,600]。
# 2) 边界层：opp={} / outline=[] / title 超长 / items 含非 dict，均应正常返回不抛异常；
#    enrich 前后入参对象不被修改（对比 deepcopy），且 traffic_score 单调不增。
# 3) 库内层（由主 Agent 在已 seed 的会话里验证）：传入真实 db/org 后，
#    traffic_score 的库内热度分应等于 _heat(_related(...)) 的独立重算值；
#    draft_answer 在无 LLM 时 demo=True，正文每段论据都能用 quote_grounded 逐字回验；
#    换一个 org 后条数与素材必须随之变化（租户隔离），空库组织走「暂无素材」诚实分支。
# 4) LLM 层：cfg.enabled=True 时真调 chat_json；把 cfg 指向不可用端点验证 LLMError 降级路径
#    仍返回 ok=True / demo=True 且字数达标。
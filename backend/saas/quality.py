"""真实知乎内容的质量口径与检索面设计（全部由 2026-12-05 真实实测驱动）。

【为什么单独一个模块】
质量门槛与查询词优先级是**产品口径**，不是某条采集路径的私有逻辑：
浅采 `run_monitor`、深采 `deep_harvest_monitor`、语料同步脚本、`/mentions` 筛选
必须用**同一把尺**，否则「前端筛出来的高质量」和「入库时认定的高质量」会打架。

【实测依据（105 条真实 zhihu_search 内容，总赞同 2575，零虚构）】
留证：%TEMP%/zhihu_real_samples.json + zhihu_saturation.json
复算：%TEMP%/main_signal_recheck.py（主代理独立复算，见 docs/真实数据质量策略.md §十一）

门槛留存率 / 信号保全：
    无门槛                     105 条 100%   赞同 2575 100%
    ≥500 字                     81 条 77.1%  赞同 2450 95.1%
    ≥500 字 且(赞≥1 或 评≥1)     61 条 58.1%  赞同 2450 95.1%   ← 采用
    ≥1000 字                    46 条 43.8%  赞同 1509 58.6%   ✗ 只当展示分层
⭐ 子集画像：字数中位 1032、41/61 条 ≥1000 字、40/61 条带真实评论、赞同最大 503。
即门槛留下的是真实深度长文 + 真实互动，不是勉强及格的 500 字帖。

查询面合格率（同样 Count=10，差 4.5 倍）：
    大疆 影石 90% | 大疆 避障 80% | 大疆 续航 70%(503赞) | 大疆 图传 66.7%
    大疆 Mini 4 Pro 66.7%(388赞) | 大疆(裸词) 60% | 大疆 炸机 50%
    大疆 售后 44.4% | 大疆 固件 20% | 大疆 Air 3 逆光 炸机 理赔(5词) 50% 但最大赞仅 1
→ 优先级：品牌×竞品 → 品牌×产品属性 → 品牌×具体型号 → 品牌×场景痛点 → 裸品牌兜底。
→ 查询词硬限 ≤3 词（多词型号如 "Mini 4 Pro" 整体算 1 词，实测该 4 空格串合格率 66.7%）。

【两个反直觉陷阱（不要用它们当质量分）】
- RankingScore 是文本相关度：极高档 ≥2.0 的 8 条里 6 条 0 赞（中位 0），与赞同非单调。
- AuthorityLevel 是身份枚举（1低/2中/3高/4超高），3/4 覆盖 100/105 条，几乎不区分；
  拿它当机构号过滤器会把语料删空（叠加 ≥500 字后只剩 4 条 / 5 赞）。
  **机构号只认 AuthorBadgeText == "已认证机构号"（实测 16 条）。**
"""
from __future__ import annotations

import re

# ---------------- 质量门槛 ----------------
MIN_CHARS = 500          # 实测：≥500 字保住 95.1% 的社区信号，砍掉 22.9% 的噪声行
DEEP_CHARS = 1000        # 只做展示分层（真实可达 46/105），绝不当入库门槛

# 安全阀：短帖 / 零互动也不能漏掉真正的危机线索。
# ⭐ 门槛的 OR clause 只保「有社区传播」的内容，而事故类内容可能刚发出、还没人赞。
# 舆情产品漏掉「起火」比多收一条水贴严重得多，所以这类词放行（仍如实打质量标）。
# **只收急性安全/监管事件词，不收品类日常抱怨词**：实测把「炸机/维权/推诿/退款难」也放进安全阀，
# 会额外放行 18 条（105→79），因为「炸机」在大疆域是高频普通抱怨词，等于把门槛作废。
_ACUTE_RX = re.compile(
    r"起火|自燃|爆炸|爆燃|召回|事故|坠机|伤人|人身伤害|触电|漏电|中毒|食品安全|异物|"
    r"集体投诉|集体维权|群体维权|联名|315|监管|约谈|立案|处罚|下架|停售")
ACUTE_MIN_CHARS = 200    # 急性事件也不收 29 字碎帖（无信息量，无法核实）

ORG_BADGE = "已认证机构号"


def is_org_account(item: dict) -> bool:
    """机构号判定：**只认 AuthorBadgeText**，不用 AuthorityLevel（实测 3/4 覆盖 100/105 条）。

    机构号不是噪声：品牌官方号的正式回应本身就是舆情产品最该抓的信号，
    所以它是**可选标签**，永远不做默认过滤。
    """
    return "机构" in str(item.get("AuthorBadgeText") or "")


# 离线虚构行的**唯一判据**：external_id 前缀。两个前缀的唯一产生点是
# seed_corpus.py 的 `corpus-{space}-{idx}` 与 services.seed_demo 的 `demo-{monitor}-{i}`；
# 真实行的 external_id 一律是接口返回的 ContentID/ContentToken，与上述两个前缀不可能碰撞。
#
# ⚠ 判据只能是「不以这两个前缀开头」，**绝不能写成 str.isdigit() 校验或清洗**。
#   随包 real_corpus.json 实测（2959 条，2026-12-06 复算）：
#     纯正整数串 1477 条 / **负整数字符串 1482 条（50.1%）** / 其它 0 条 / 演示前缀 0 条。
#   负号来自站外内容哈希（如 -508373674409423609），是接口原样返回的真实 ContentID。
#   `"-508…".isdigit()` 为 False —— 用 isdigit 当「真实性校验」会**当场砍掉一半真实语料**。
#   （旧注释写的「2619/2619 全为数字串」是更早一批快照，且「数字串」这个措辞本身诱导 isdigit。）
#
# 为什么**不用**其它看似可用的判据（每条都有实测反例）：
#   ① url 为空：今天同延，但不是构造保证 —— 落库直写 it.get("Url")，质量门槛从不校验 Url，
#      接口漏返 Url 的真实行会被误判成虚构。
#   ② content_type 为空：站外采集池 4894 条 ContentType 全为 ""，映射后为 NULL，判据当场失效。
#   ③ url 不含 zhihu.com：会把站外**真实**内容误判成虚构。
#   ④ authenticity：那是广告/水军/反串判定，实测演示行与真实行都有 real_user，与来源无关。
# 也不落 is_demo 列：init_db 的 ALTER 范式是 BOOLEAN DEFAULT 0 且全文件无回填先例，
# 加列会让存量 16570 条虚构行读回「真实」——派生判据零迁移且没有这个陷阱。
DEMO_PREFIXES = ("corpus-", "demo-")


def is_demo_row(m) -> bool:
    """该行是否为离线演示（原创虚构）内容。接受 ORM 对象或 dict。

    **fail-closed**：传入既不是 dict、也没有 external_id 的对象一律抛 TypeError。
    真实翻车（2026-12-06 对抗审查坐实）：growth.py 把 `_related` 的 `(mention, hit)` 元组
    整个传进来，旧写法 getattr 取不到属性 → 返回 "" → 恒判 False，
    于是纯虚构素材生成的长文被盖上「素材取自真实采集语料」。
    这类「形状不对就静默说不是演示」的失败方向恰好是最危险的一侧，必须响亮失败。
    """
    if isinstance(m, dict):
        eid = m.get("external_id", "")
    elif hasattr(m, "external_id"):
        eid = m.external_id
    else:
        raise TypeError(f"is_demo_row 需要 Mention 或 dict，收到 {type(m).__name__}；"
                        "形状不对时绝不静默判为「非演示」")
    return str(eid or "").startswith(DEMO_PREFIXES)


def demo_sql(column):
    """同一判据的 SQL 形式，供过滤/EXISTS 探针用，避免口径分叉。"""
    from sqlalchemy import or_
    return or_(*[column.like(p + "%") for p in DEMO_PREFIXES])


def int_or_none(v):
    """接口数值字段的统一口径：缺失/非法一律 None，**绝不补 0**。

    0 是合法值（真的没人赞），None 是「接口没给」，两者在影响力加权与 UI 上必须可区分。
    """
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v.strip())
    return None


MISSING = "未返回"      # 与 backend/report.py 同一口径：接口未返回该字段，不代表 0、不代表匿名


def votes_text(n) -> str:
    """赞同的**展示**口径：缺失 → 「未返回」；0 是合法值，如实显示 0。

    聚合/排序里 None→0 是可接受的下界占位，但**呈现给用户**时绝不能把
    「接口没给」写成「0 赞」——那是在用缺失数据断言结论。
    """
    v = int_or_none(n)
    return MISSING if v is None else str(v)


def comment_count(item: dict) -> int:
    """评论数：优先 CommentCount，缺失时退化为 CommentInfoList 实际长度（都没有则 0）。

    这里返回 0 而不是 None 是刻意的：它只用于「有没有互动」的布尔判断，
    落库的 comment_count 列沿用既有 NOT NULL 语义，缺失语义由 is_summary 承载。
    """
    n = int_or_none(item.get("CommentCount"))
    if n is not None:
        return max(0, n)
    lst = item.get("CommentInfoList")
    return len(lst) if isinstance(lst, list) else 0


def body_text(item: dict) -> str:
    """正文：优先 ContentText（真实长文），缺失才退 Summary（接口摘要）。"""
    return str(item.get("ContentText") or item.get("Summary") or "")


def is_summary(item: dict) -> bool:
    """本条是否只有接口摘要（question_answers 实测只给 Summary，13~214 字）。"""
    return not bool(item.get("ContentText"))


def quality(item: dict, text: str = "") -> dict:
    """判定一条真实内容是否达到 ⭐ 入库门槛，并给出**可留证的原因**。

    返回 {"pass": bool, "reason": str, "chars": int, "upvotes": int|None,
          "comments": int, "org": bool, "critical": bool, "deep": bool}
    reason 在通过时为 ""，未通过时是机器可读短语，便于按原因聚合计数。
    """
    t = text if text else body_text(item)
    n = len(t)
    up = int_or_none(item.get("VoteUpCount"))
    cc = comment_count(item)
    critical = bool(_ACUTE_RX.search(t)) and n >= ACUTE_MIN_CHARS
    interacted = (up is not None and up >= 1) or cc >= 1
    ok = (n >= MIN_CHARS and interacted) or critical
    if ok:
        reason = ""
    elif n < MIN_CHARS and not interacted:
        reason = "短于500字且无互动"
    elif n < MIN_CHARS:
        reason = "短于500字"
    else:
        reason = "无赞同且无评论"
    return {"pass": ok, "reason": reason, "chars": n, "upvotes": up, "comments": cc,
            "org": is_org_account(item), "critical": critical, "deep": n >= DEEP_CHARS}


def quality_fields(item: dict, text: str = "") -> dict:
    """落库用的质量信号字段（与 Mention 列一一对应）。

    这些字段原来在 DB 边界被整体丢弃，导致前端**无法**按质量筛选 —— 不是 UI 没做。
    """
    t = text if text else body_text(item)
    q = quality(item, t)
    return {
        "content_type": (item.get("ContentType") or None),
        "authority_level": (str(item["AuthorityLevel"]) if item.get("AuthorityLevel") is not None else None),
        "author_badge_text": (item.get("AuthorBadgeText") or None),
        "ranking_score": item.get("RankingScore") if isinstance(item.get("RankingScore"), (int, float)) else None,
        # comment_count 列是 NOT NULL DEFAULT 0（V11 既有），所以这里给 int：
        # 优先 CommentCount，缺失退 CommentInfoList 实际长度。「接口未提供」的语义由
        # is_summary 承载（真实 zhihu_search 实测 105/105 条都返回 CommentCount）。
        "comment_count": comment_count(item),
        "is_org_account": q["org"],
        "is_summary": is_summary(item),
        "quality_pass": q["pass"],
        "content_chars": q["chars"],
    }


# ---------------- 检索面：按产业空间配置产品属性词 / 型号 ----------------
# 实测最高产的三类是「品牌×竞品」「品牌×产品属性」「品牌×具体型号」，
# 而原来的通用投诉词表（翻车/投诉/质量问题/虚标/故障/维权/降价/缺陷）一个都没覆盖。
# 属性词按品类给，不用一张通用投诉词表打天下。
ATTR_WORDS = {
    "大疆": ["避障", "续航", "图传", "画质", "云台", "炸机"],
    "小鹏": ["智驾", "续航", "充电", "底盘", "交付", "车机"],
    "华为": ["续航", "信号", "发热", "影像", "鸿蒙", "适配"],
    "影石": ["全景", "防抖", "画质", "续航", "收音", "出海"],
    "小米汽车": ["续航", "智驾", "底盘", "交付", "做工", "车机"],
    "米哈游": ["抽卡", "版本", "剧情", "优化", "氪金", "运营"],
    "霸王茶姬": ["热量", "口感", "加盟", "食安", "门店", "价格"],
    "飞书": ["多维表格", "OKR", "绩效", "私有化", "审批", "文档"],
}
# 型号词不含品牌前缀，拼接时统一加；多词型号在词数统计里整体算 1 词。
MODEL_WORDS = {
    "大疆": ["Mini 4 Pro", "Mavic 3 Pro", "Air 3", "Pocket 3", "Neo"],
    "小鹏": ["MONA M03", "P7+", "G6", "X9"],
    "华为": ["Mate 70", "Pura 70", "Mate X6", "HarmonyOS NEXT"],
    "影石": ["Insta360 X4", "Ace Pro 2", "X5", "GO 3S"],
    "小米汽车": ["SU7", "SU7 Ultra", "YU7"],
    "米哈游": ["原神", "崩坏星穹铁道", "绝区零"],
    "霸王茶姬": ["伯牙绝弦", "万里木兰"],
    "飞书": ["飞书妙记", "飞书多维表格"],
}
# 场景痛点：实测合格率明显低于属性词（售后 44.4% / 固件 20%），所以排在属性与型号之后。
PAIN_WORDS = {
    "大疆": ["售后", "固件", "理赔"],
    "小鹏": ["售后", "OTA", "投诉"],
    "华为": ["售后", "适配", "投诉"],
    "影石": ["售后", "固件", "退货"],
    "小米汽车": ["售后", "交付", "投诉"],
    "米哈游": ["策划", "退款", "投诉"],
    "霸王茶姬": ["食安", "加盟", "投诉"],
    "飞书": ["涨价", "私有化", "吐槽"],
}
# 未知品牌的兜底：不编造品类属性词，只保留最通用的两个场景词。
PAIN_FALLBACK = ["售后", "实测"]

# 多词型号：词数统计时整体折成 1 词（"大疆 Mini 4 Pro" 实测 66.7% 合格，不能按 4 词砍掉）
_MULTIWORD = sorted({m for ms in MODEL_WORDS.values() for m in ms if " " in m}
                    | {"HarmonyOS NEXT", "乾崑智驾 ADS", "Insta360 X4", "Ace Pro 2"},
                    key=len, reverse=True)
MAX_TERMS = 3


def term_count(q: str) -> int:
    """语义词数：多词型号整体算 1 词，其余按空白切分。"""
    s = (q or "").strip()
    for m in _MULTIWORD:
        if m in s:
            s = s.replace(m, "M")
    return len(s.split())


def cap_query(q: str, max_terms: int = MAX_TERMS) -> str:
    """把查询词压到 ≤max_terms 词；从右往左丢词，永不丢掉第一个词（品牌）。

    实测 5 词查询「大疆 Air 3 逆光 炸机 理赔」最大赞同只有 1 —— 长查询不是更精准，是更空。
    返回 "" 表示该查询词无效（调用方应跳过，不要拿空串去打接口）。
    """
    s = " ".join((q or "").split())
    if not s:
        return ""
    if term_count(s) <= max_terms:
        return s
    # 超词：优先保住「品牌 + 一个多词型号」，否则逐词右截
    parts = s.split()
    while len(parts) > 1 and term_count(" ".join(parts)) > max_terms:
        parts.pop()
    out = " ".join(parts)
    return out if term_count(out) <= max_terms else ""


def _join(brand: str, word: str) -> str:
    """品牌 × 词：词里已含品牌就不重复前缀（用户 keywords 常自带品牌）。"""
    w = (word or "").strip()
    if not w:
        return ""
    if not brand:
        return cap_query(w)
    if brand in w:
        return cap_query(w)
    return cap_query(f"{brand} {w}")


def build_queries(brand: str, keywords=None, competitors=None) -> list[str]:
    """按实测产出率排序的检索面。竞品组合排最前，**结构上保证不会被 cap 截掉**。

    原实现的顺序是 品牌 → keywords → 通用痛点(10) → 竞品，再 [:16] / [:6] 截断，
    结果 8 个预置空间**全部只监控到第 1 个竞品**（浅采深采逐字相同的丢弃集合）。
    """
    b = (brand or "").strip()
    comps = [c.strip() for c in (competitors or []) if c and c.strip()]
    kws = [k.strip() for k in (keywords or []) if k and k.strip()]
    attrs = ATTR_WORDS.get(b, [])
    models = MODEL_WORDS.get(b, [])
    pains = PAIN_WORDS.get(b, PAIN_FALLBACK if b else [])
    qs: list[str] = []
    qs += [_join(b, c) for c in comps]                 # ① 品牌×竞品（实测 90%）
    qs += [_join(b, a) for a in attrs]                 # ② 品牌×产品属性（80/70/66.7%）
    qs += [_join(b, m) for m in models]                # ③ 品牌×具体型号（66.7%，388 赞）
    qs += [cap_query(k) for k in kws]                  # ④ 用户自定义维度
    qs += [_join(b, p) for p in pains]                 # ⑤ 品牌×场景痛点（50/44.4%）
    qs += [cap_query(c) for c in comps]                # ⑥ 裸竞品（对比面兜底）
    qs += [b]                                          # ⑦ 裸品牌兜底（60% 但 0 赞多，排最后）
    return [q for q in dict.fromkeys(qs) if q]


def take_dims(queries: list[str], cap: int) -> tuple[list[str], list[str]]:
    """取前 cap 维，并**返回被丢弃的维度**以便留证（原来是静默 [:cap]）。"""
    cap = max(1, int(cap))
    return queries[:cap], queries[cap:]
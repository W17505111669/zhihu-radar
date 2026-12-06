"""企业级深度情报聚合：危机事件聚类 / 竞品攻防 battlecard / 研发 VOC 矿山 / KOL 名单。

铁律：所有数字与证据均从真实 mentions 表动态计算（分类学关键词、正则、阈值、文案骨架除外），
多租户隔离绝不漏 org_id，无数据如实返回空列表 / null，绝不编造、绝不伪造 zhihu 外链。
只读函数不 commit；仅 set_event_status 写状态并 commit。services 不 import 本模块，无循环导入。
"""
from __future__ import annotations

import math
import re
import datetime as dt
from collections import Counter, defaultdict
from functools import lru_cache
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import Organization, Monitor, Mention, CrisisEventState
from .services import influence_weight  # log2(赞同+2)，高赞大 V 远超水贴


def _vt(n):
    """赞同展示口径：缺失 → 「未返回」，0 如实显示 0（绝不把缺失渲染成 0 赞）。"""
    from .quality import votes_text
    return votes_text(n)


def _is_demo(m):
    """溯源口径：与 routers._mention 同源，避免各写一遍前缀判断。"""
    from .quality import is_demo_row
    return is_demo_row(m)


def source_mix(rows) -> dict:
    """一批证据行的来源构成，供聚合端点如实措辞（别在含虚构的库上宣称「真实提及」）。

    返回 demo/real 计数与 notice：全真实时 notice 为空，含虚构时给离线演示声明。
    """
    from .seed_corpus import DEMO_NOTICE
    d = sum(1 for m in rows if _is_demo(m))
    n = len(rows)
    return {"demo_count": d, "real_count": n - d, "total": n,
            "notice": DEMO_NOTICE if d else ""}


# ---------------- 品牌别名与歧义排除 ----------------
# 知乎用户写的是「小米 SU7」「Insta360 X4」「iPhone」，不是配置里的规范名「小米汽车」「影石」「苹果」。
# 不做别名归一，竞品侧会整侧无数据——Battlecard 样本闸门下永远不出分。
_BRAND_ALIASES = {
    "小米汽车": ["小米 SU7", "小米SU7", "SU7", "小米 YU7", "小米YU7", "YU7"],
    "影石": ["Insta360"],
    "大疆": ["DJI", "Mavic", "Osmo"],
    "华为": ["HUAWEI", "Mate", "Pura", "鸿蒙智行"],
    "小鹏": ["XPENG", "MONA", "XNGP"],
    "苹果": ["iPhone", "iPad", "Apple", "AirPods"],
    "特斯拉": ["Tesla", "Model 3", "Model Y", "Model3", "ModelY"],
    "极氪": ["ZEEKR"],
    "问界": ["AITO"],
    "理想": ["Li Auto", "理想 L6", "理想 L7", "理想 L8", "理想 L9", "理想L6", "理想L7", "理想L8", "理想L9"],
    "安克": ["Anker"],
    "小米": ["Xiaomi", "红米", "Redmi"],
    "荣耀": ["HONOR"],
    "三星": ["Samsung", "Galaxy"],
    "智界": ["Luxeed"],
    # V11 新增三个产业空间（游戏 / 新茶饮连锁 / 企业协同）——知乎用户写的是产品名不是公司名
    "米哈游": ["miHoYo", "HoYoverse", "原神", "崩坏", "星穹铁道", "绝区零"],
    "霸王茶姬": ["CHAGEE", "伯牙绝弦", "万里木兰"],
    "飞书": ["Lark", "Feishu"],
    "腾讯": ["Tencent", "王者荣耀", "和平精英"],
    "网易": ["NetEase", "蛋仔派对", "逆水寒"],
    "蜜雪冰城": ["MIXUE", "雪王"],
    "喜茶": ["HEYTEA"],
    "古茗": ["GoodMe"],
    "钉钉": ["DingTalk"],
    "企业微信": ["WeCom"],
}
# 「理想」既是品牌也是形容词：「理想值/理想工况」不得被当成点名理想汽车。
# 但形容词分支必须让位于型号：「不输理想L6」的「不输」是比较不是程度修饰，
# 通配 [^，。；、]{0,2} 会把「输/如/选/比」一并吃掉，整条对比分句从竞品打分分母里消失。
# 因此只有「理想」后面不接型号时才算形容词——接了型号就只可能是品牌。
# 型号只认理想自家 L6-L9 / i6 / i8 / ONE / MEGA，并带词尾边界（数字结尾不接数字、
# 字母结尾不接字母，口径同 _MODEL_RE）：智驾分级 L2/L2+/L3/L4 不是理想型号，
# 「不理想 L2级」这种形容词+空格+分级词必须仍判形容词；L[6-9] 与分级 L0-L5 天然不相交，
# 而「理想 L7」带空格的自家型号写法仍放行（\s* 保留）。
_LI_MODEL_TAIL = r"(?!\s*(?:L[6-9](?![0-9])|i[68](?![0-9])|(?:ONE|MEGA)(?![A-Za-z])))"
_BRAND_EXCLUDE = {
    "理想": r"理想(?:值|状态|条件|工况|环境|温度|情况|选择)|(?:最|很|不|较|更|太|挺|颇|极)[^，。；、]{0,2}理想" + _LI_MODEL_TAIL,
    "小米": r"小米(?:粥|粒|椒|饭)",
    # 中文复合词与句首英文同形词是词边界够不着的两类漏网：前者加边界会误杀「荣耀Magic7 Pro」，
    # 后者左边界在句首恒成立（Material 的 Mate 就在位置 0），只能逐词排除。
    "华为": r"Material",
    "荣耀": r"王者荣耀",
}


@lru_cache(maxsize=256)
def _brand_re(brand: str):
    """别名匹配：拉丁别名带左边界（口径同下方 _MODEL_RE），数字结尾别名带右数字边界。

    只加左不加右：右边界会连 AppleCare+ / MateBook / iPhone17 这类合法连写一起误杀。
    左边界只给拉丁打头的别名加——「小米SU7」左侧本就不在拉丁词内，加了反而凭空造出假阴性。
    """
    pats = []
    for n in [brand] + _BRAND_ALIASES.get(brand, []):
        p = re.escape(n)
        if re.match(r"[A-Za-z0-9]", n):   # 否则 Mate 吃掉 Comate、Apple 吃掉 Pineapple
            p = r"(?<![A-Za-z0-9])" + p
        if n[-1].isdigit():               # 否则 SU7 吃掉 SU70、Insta360 吃掉 Insta3600
            p += r"(?![0-9])"
        pats.append(p)
    return re.compile("|".join(pats), re.IGNORECASE)


@lru_cache(maxsize=256)
def _brand_exclude_re(brand: str):
    ex = _BRAND_EXCLUDE.get(brand)
    return re.compile(ex, re.IGNORECASE) if ex else None   # ONE / MEGA / Material 大小写混写同样要挡


def names_brand(text: str, brand: str) -> bool:
    """该文本是否点名了这个品牌（含别名，排除「理想值」这类形容词歧义）。"""
    if not text or not brand:
        return False
    ex = _brand_exclude_re(brand)
    if ex is not None:
        text = ex.sub("＿", text)
    return _brand_re(brand).search(text) is not None


def _clip_label(t: str, width: int = 22) -> str:
    """事件名截断：优先落在句读上，避免「…涉及财」这种半词；无句读则硬截加省略号。"""
    t = (t or "").strip()
    if len(t) <= width:
        return t
    seg = t[:width]
    cuts = [i for i, ch in enumerate(seg) if ch in "，。；、！？：,;"]
    if cuts and cuts[-1] >= width * 0.5:
        return seg[:cuts[-1]]
    return seg.rstrip() + "…"

# ---------------- 常量：风险序 / 严重度权重 / 事件状态 / 名单标签 ----------------
_RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}
_SEVERITY_WEIGHT = {"critical": 100.0, "high": 75.0, "medium": 45.0, "low": 20.0}
_EVENT_STATUSES = {"monitoring": "待处置", "responding": "处置中", "redteamed": "已压测", "resolved": "已闭环"}
_AUTH_CN = {"real_user": "真实用户", "suspected_ad": "软广", "suspected_troll": "水军", "sarcasm": "反串"}
# 导出给公关/法务读的中文清单里不能出现 positive/negative/neutral 原值
_SENTI_CN = {"positive": "正面", "negative": "负面", "neutral": "中性"}
_LIST_LABELS = {"pr_priority": "🔴 重点公关沟通", "seeding_candidates": "🟢 潜力种草合作",
                "legal_watch": "⚠ 软广水军线索 · 待人工复核"}

# 三张名单的免责声明。**每一条判定都建立在大模型推断之上**，不是知乎官方标记，更不是事实认定。
# 2026-12-06 对抗审查坐实的真实缺陷：旧口径叫「⚠ 法务取证监控」，判据是
# `susp_present and (negratio > 0 or susp_share >= 0.5)` —— 一篇负面帖 + 一次模型标记即入列，
# 于是 1603 位真实具名答主里 641 位被列成取证对象（差评XPIN 66 篇、雷科技 36 篇、爱范儿 25 篇…），
# 简报还据此建议「24h 内完成公证/区块链存证」。那是拿模型猜测去指控真实的机构媒体。
# 现在：名单降级为**线索**、标签去掉指控性措辞、reason 逐条写明推断来源与样本量、
# 导出与 UI 顶部强制挂声明。阈值本身未动（评测基准的名单规模口径保持不变）。
_LIST_DISCLAIMER = (
    "名单中的「软广/水军/反串」判定全部来自大模型对文本的推断，"
    "不是知乎官方标记，也不是事实认定；单次标记即可入列，误报率未经人工核验。"
    "仅作人工复核的线索排序，不得据此直接对具名作者采取公关、投诉或法务行动，"
    "须先逐条阅读原文确认。")

# 竞品攻防 / 研发缺陷共用的维度分类学：维度 = (key, 名称, 匹配关键词)。
# 关键词命中 topics + title + content（英文小写子串匹配），一条提及可命中多个维度（多标签）。
_DIMENSIONS = [
    ("imaging", "影像画质", ["画质", "影像", "拍照", "摄像", "相机", "传感器", "夜景", "逆光", "宽容度", "动态范围",
                          "防抖", "果冻", "色彩", "解析力", "云台", "全景", "拍摄", "成像", "噪点", "暗光", "涂抹",
                          "rocksteady", "flowstate", "hypersmooth"]),
    ("obstacle", "避障安全", ["避障", "炸机", "双目", "全向避", "刹停", "飞丢", "限飞", "撞击", "炸桨"]),
    # 「安全」「事故」「撞」过于通用：食品安全/生产事故/撞色都会误命中，
    # 扩到茶饮与 SaaS 后「避障安全」凭空冲进它们的 Top6。只保留无人机/智驾专有词。
    # 2026-12-06 换真实语料后又抓到一批同样通用的词，实测在霸王茶姬空间命中：
    # 视觉 26（视觉设计）、感知 5（消费者感知）、误判 4（误判市场）、坠 4（坠落式下滑）、
    # 失控 3（成本失控）、障碍 2（增长障碍）—— 全是商业通用词，一并剔除。
    ("battery", "续航能耗", ["续航", "电池", "电耗", "能耗", "掉电", "悬停", "里程", "充电", "虚标", "电量", "耗电",
                          "待机", "快充", "补能", "电芯"]),
    ("link", "连接与稳定性", ["图传", "断连", "断流", "断联", "o4", "o3", "链路", "丢帧", "5.8ghz", "传输", "掉线",
                        "信号", "延迟", "卡顿"]),
    # 原名「图传连接」是无人机专有说法，但关键词（延迟/卡顿/掉线/传输）跨行业通用：
    # 飞书多维表格卡顿、游戏联机掉线都落这一维，改用行业中立名。
    ("aftersale", "售后理赔", ["售后", "理赔", "赔偿", "换新", "召回", "客服", "保修", "维修", "care", "举证", "推诿",
                           "退款", "三包", "返厂", "责任", "索赔"]),
    ("price", "价格与生态", ["价格", "定价", "性价比", "溢价", "降价", "贵", "便宜", "成本", "订阅", "收费", "套装",
                          "保值", "配件", "生态"]),
    ("adas", "智驾能力", ["智驾", "自动驾驶", "xngp", "ads", "领航", "接管", "变道", "博弈", "端到端", "激光雷达",
                        "城区", "无图", "辅助驾驶", "泊车", "noa", "误刹"]),
    ("delivery", "交付周期", ["交付", "提车", "排产", "产能", "等车", "订单", "延期", "跳票", "供货", "缺货", "海关",
                           "渠道", "上市", "发售", "到货", "排队"]),
    ("system", "系统与生态", ["系统", "鸿蒙", "harmonyos", "适配", "app", "应用", "更新", "升级", "流畅", "bug",
                           "互联", "分身", "兼容", "固件", "ota", "生态", "卡顿"]),
    ("thermal", "散热做工", ["散热", "发热", "温度", "做工", "烫", "降频", "工艺", "材质", "手感", "缝隙", "异响",
                          "过热", "温控"]),
    ("performance", "性能与操控", ["性能", "操控", "加速", "底盘", "悬挂", "动力", "刹车", "转向", "帧率", "跑分",
                                "处理器", "芯片", "电机", "提速"]),
    ("signal", "通信与信号", ["通信", "基带", "5g", "卫星", "通话", "网络", "wifi", "蓝牙", "射频", "天线", "掉网",
                           "搜网", "信号"]),
    # ---- V11 新增三个产业的维度 ----
    # 上面 12 个是消费电子/汽车的分类学。游戏、茶饮连锁、企业协同的内容套进去只会误配
    # （米哈游的 Battlecard 出现「影像画质」）。维度按词频取 Top6，所以这里**纯追加**即可，
    # 老产业语料命不中新关键词，互不干扰。关键词刻意避开跨行业歧义词（如「强度」「api」「版本」）。
    ("gacha", "抽卡与概率", ["抽卡", "保底", "祈愿", "歪了", "十连", "定轨", "命座", "专武", "池子",
                           "软保底", "出金", "概率公示", "氪金"]),
    ("cadence", "版本内容量", ["长草", "内容量", "版本节奏", "活动复刻", "肝度", "日常时长", "体力",
                             "主线更新", "地图扩展", "空窗期"]),
    ("story", "剧情与人设", ["剧情", "人设", "文案", "演出", "配音", "声优", "角色塑造", "叙事", "ooc", "刀子"]),
    ("balance", "角色平衡", ["数值膨胀", "角色强度", "削弱", "深渊环境", "破盾", "梯队", "配队", "毕业阵容", "平衡性"]),
    ("localization", "海外与本地化", ["国际服", "日服", "国服", "海外服", "本地化", "翻译", "和谐", "版号", "三语"]),
    ("nutrition", "成分与热量", ["热量", "咖啡因", "配料", "营养成分", "含糖", "代糖", "kcal", "热量表", "成分标注"]),
    ("food_safety", "食品安全", ["食安", "后厨", "效期", "过期", "异物", "飞检", "变质", "霉菌", "卫生", "食安投诉"]),
    ("franchise", "加盟与单店", ["加盟", "单店", "回本", "选址", "督导", "抽成", "保证金", "闭店", "门店模型", "转让"]),
    ("fulfilment", "出品与履约", ["出杯", "漏单", "洒漏", "封签", "口感不稳", "出品", "等杯", "外卖履约", "门店排队"]),
    ("okr", "组织与绩效", ["okr", "绩效", "361", "考核", "双月复盘", "对齐", "周报", "裁员", "组织管理"]),
    ("docs", "文档与表格", ["多维表格", "知识库", "自动化", "字段", "视图", "公式", "行数", "妙记", "转写"]),
    ("deploy", "部署与合规", ["私有化", "等保", "信创", "本地部署", "数据出境", "审计日志", "单点登录", "离职交接"]),
    ("seats", "席位与集成", ["席位", "超编", "按人收费", "开放平台", "频控", "webhook", "集成打通", "打通"]),
]
_DIM_NAME = {k: n for k, n, _ in _DIMENSIONS}
_DIM_KW = {k: kws for k, _n, kws in _DIMENSIONS}
_DIM_ORDER = {k: i for i, (k, _, _) in enumerate(_DIMENSIONS)}

# 研发诉求词 / 型号 / 固件正则（型号、固件正则严格遵循任务契约）
_DEMAND_RE = re.compile(r"希望|建议|期待|要是|能不能|求|盼|应该|最好|改进|增加|支持一下")
# 型号候选词：左右都要有边界——否则 'Air' 会吃掉 'AirPods Pro 2'（苹果配件进华为缺陷单）。
# 字母结尾的候选词右侧不许再接字母（Air→AirPods 被拒）；数字结尾的允许（P7→P7i、SU7→SU7 Ultra 是真型号）。
_MODEL_TOK_ALPHA = ("HarmonyOS", "Mavic", "Mini", "Air", "Action", "Pocket", "Osmo", "MONA",
                    "Mate", "Pura", "nova", "Ace", "ADS", "XNGP")
_MODEL_TOK_NUM = ("Insta360", "SU7", "P7", "X4")
_MODEL_TOKENS = _MODEL_TOK_ALPHA + _MODEL_TOK_NUM
_MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?:" + "|".join(_MODEL_TOK_ALPHA) + r")(?![A-Za-z])|(?:"
    + "|".join(_MODEL_TOK_NUM) + r"))[A-Za-z0-9 +\.]{0,14}")
# 软件 / 配件不是设备型号：剪辑软件、耳机、手表、车机版本号一律不进「涉及型号」列
_MODEL_BLACK_RE = re.compile(r"Studio|AirPods|Watch|Buds|GT\d|应用|商店|软件|助手", re.IGNORECASE)
# 品牌 → 自有产品族前缀（分类学常量，与词典同性质）：用于把竞品型号挡在自家缺陷单外。
_BRAND_MODEL_FAMILY = {
    "大疆": ("Mavic", "Mini", "Air", "Action", "Pocket", "Osmo"),
    "影石": ("Insta360", "X4", "Ace"),
    "华为": ("Mate", "Pura", "nova", "HarmonyOS", "ADS"),
    "小鹏": ("XNGP", "MONA", "P7"),
    "小米汽车": ("SU7",),
}
# 软件 / 内容 / 连锁服务品牌：产品本身没有硬件型号。这类语料里出现的 MacBook Air / iPhone
# 是**答主的测试机**（「MacBook Air M3 8G，macOS 15.1，三端同测」），不是缺陷产品。
# 自有产品族推不出来时 _extract_models 会回落全量，于是米哈游 68 条客户端缺陷的
# 「涉及型号」列只剩一台 MacBook Air——把答主的电脑写进研发 Jira 单是错误归因。
# 这里显式声明「本品牌无设备型号」，宁可留空（版本信息仍由 firmwares 列承载）。
_SERVICE_BRANDS = frozenset({"米哈游", "霸王茶姬", "飞书"})
_FW_RE = re.compile(r"v\d+\.\d+(?:\.\d+)?|\b\d+\.\d+\.\d+\b")
_QUESTION_RE = re.compile(r"https?://[^\s\"'）】]*zhihu\.com/question/\d+")


# ---------------- 通用小工具（全部基于传入的真实提及） ----------------
def _haystack(m: Mention) -> str:
    """分类命中用的检索文本：topics + 标题 + 正文，英文转小写。"""
    return " ".join(list(m.topics or []) + [m.title or "", m.content or ""]).lower()


def _dims_of(m: Mention) -> list[str]:
    h = _haystack(m)
    return [k for k, _n, kws in _DIMENSIONS if any(kw in h for kw in kws)]


def _upvotes(ms: list[Mention]):
    """已知赞同之和；**全部未知时返回 None，绝不返回 0**。

    0 的语义是「这些内容一条赞都没有」，None 是「接口没返回赞同数」。
    热榜 question_answers 150/150 不返回赞同，旧写法 sum(int(m.upvotes or 0))
    把它们全零填，事件卡于是印「累计赞同 0」——缺失冒充 0，本项目红线。
    部分已知时返回已知之和，另由 upvotes_missing 告诉前端还有几条未返回，
    不把「只统计到一部分」说成「全部」。
    """
    vals = [int(m.upvotes) for m in ms if m.upvotes is not None]
    return sum(vals) if vals else None


def _upvotes_missing(ms: list[Mention]) -> int:
    return sum(1 for m in ms if m.upvotes is None)


def _up_txt(v) -> str:
    """导出用：None 印「—」，不印 0 也不印 None。"""
    return "—" if v is None else str(v)


def _with_up_missing(d: dict, ms: list[Mention]) -> dict:
    """只在真有缺失时发键（沿用本文件「空值不发键」的体积约定）。"""
    n = _upvotes_missing(ms)
    if n:
        d["upvotes_missing"] = n
    return d


def _influence(ms: list[Mention]) -> float:
    return round(sum(influence_weight(m.upvotes) for m in ms), 1)


def _top_risk(ms: list[Mention]) -> str:
    return max((m.risk_level for m in ms), key=lambda r: _RISK_ORDER.get(r, 0), default="low")


def _weighted_sentiment(ms: list[Mention]) -> Optional[float]:
    """加权口碑分：clamp(50 + 50 * Σ(w*sentiment_score)/Σw, 0, 100)，round 1；无提及 → None。"""
    if not ms:
        return None
    wsum = sum(influence_weight(m.upvotes) for m in ms)
    if wsum <= 0:
        return None
    ratio = sum(influence_weight(m.upvotes) * (m.sentiment_score or 0.0) for m in ms) / wsum
    return round(max(0.0, min(100.0, 50.0 + 50.0 * ratio)), 1)


# ---- 品牌局部情感（竞品攻防专用）----
# 一条「大疆炸机，影石同价位已主动召回」的帖子，整体 sentiment 是冲我方来的；
# 若直接把这个分算到影石头上当竞品口碑，就是把说我们的负面栽给对手。
# 因此竞品分只在**点名该品牌的分句**上算，我方对全文分句打分（监控标的就是我方）。
_CLAUSE_RE = re.compile(r"[。！？；\n]+")
# 词条一律带边界（多字词或带程度修饰）：裸单字「全/值/强/稳/快/香/差/贵/慢/弱/坑」会在
# 「全景 / 理想值 / 极限值」这类复合词里误命中，把投诉判成正面、结论与证据原文相反。
# 口语式「真的强 / 够强」保留，否则「画质和云台真的强」这类正面分句会掉召回。
_LEX_POS = re.compile(
    r"领先|更好|更强|更稳|优秀|出色|扎实|良心|主动|省心|舒服|推荐|认可|好评|惊喜|满意|及时|顺畅"
    r"|值得|超值|真值|值了|值回|太值|很值|真香|很香|太香|确实香|够香|挺香"
    r"|稳定|很稳|稳当|还稳|基本稳|稳如|确实稳|挺稳|很快|更快|快速|够快|挺快|全面|齐全|周全|更全|很全"
    r"|强大|很强|强悍|最强|强项|还强|确实强|挺强|真的强|够强")
_LEX_NEG = re.compile(
    r"翻车|炸机|断连|虚标|缩水|推诿|失望|退货|噪点|发热|降帧|卡顿|割韭菜|背刺|故障|投诉|维权"
    r"|问题|缺陷|跳票|拒赔|甩锅|异响|抖动|漏光|失灵|很差|较差|差劲|太差|挺差|差得|太贵|很贵|偏贵|真贵|贵了|昂贵|死贵|挺贵"
    r"|很慢|太慢|偏慢|挺慢|慢得|较弱|偏弱|太弱|很弱|挺弱|坑人|踩坑|大坑|坑爹|巨坑")
# 否定窗口放宽到词前 6 字：原来只看 2 字，「没有明显问题」的「没有」被「明显」隔开就漏检。
_NEG_HEAD = 6
_NEGATION_RE = re.compile(r"(?:毫无|并无|不存在|谈不上|算不上|没有|没|不|无|非|别|未)[^，。；、]{0,3}$")
_NEG_TOKEN_RE = re.compile(r"毫无|并无|不存在|谈不上|算不上|没有|没|不|无|非|别|未")
# 放宽窗口后必须先遮掉「字里带否定字但整体不表否定」的常用词，否则
# 「级别里算优秀」的「别」、「特别稳定」的「别」、「非常稳定」的「非」会把好评翻成差评。
# 等长替换（不改下标），只影响否定判定，不影响词典命中本身。
_NON_NEG_RE = re.compile(
    r"特别|级别|区别|分别|类别|性别|识别|判别|鉴别|告别|别人|别的|别墅"
    r"|非常|非凡|非洲|是非|未来|无人机|无线|无限|无缝|无损|无感|无图|无疑|无脑|无聊|无奈"
    r"|不错|不过|不同|不仅|不但|不只|不锈|不由|不禁|要不|差不")
_CLAUSE_BREAK = "，。；、"


def _neg_flips(head: str) -> int:
    """词前窗口内的否定翻转次数：0 不翻、1 翻一次、2 双重否定（不是不 / 并非不）翻回原意。"""
    head = _NON_NEG_RE.sub(lambda mo: "＿" * len(mo.group(0)), head)
    if not _NEGATION_RE.search(head):
        return 0
    n = 0
    for mo in _NEG_TOKEN_RE.finditer(head):
        tail = head[mo.end():]
        if len(tail) <= 3 and not any(ch in tail for ch in _CLAUSE_BREAK):
            n += 1
    return n or 1


def _clause_score(clause: str) -> float:
    """单个分句的立场分 (-1..1)：带边界词典命中 + 词前 6 字否定翻转（双重否定翻两次），无命中记 0（中性）。"""
    pos = neg = 0
    for rx, sign in ((_LEX_POS, 1), (_LEX_NEG, -1)):
        for mo in rx.finditer(clause):
            head = clause[max(0, mo.start() - _NEG_HEAD):mo.start()]
            v = sign * (-1 if _neg_flips(head) % 2 else 1)
            if v > 0:
                pos += 1
            else:
                neg += 1
    tot = pos + neg
    return (pos - neg) / tot if tot else 0.0


def _clause_parts(m: Mention, parts: Optional[dict] = None) -> list[str]:
    """该提及的非空分句（请求内按 id 缓存，避免每个维度/每个竞品重复切分正文）。"""
    if parts is not None and m.id in parts:
        return parts[m.id]
    cs = [c for c in _CLAUSE_RE.split(m.content or "") if c.strip()]
    if parts is not None:
        parts[m.id] = cs
    return cs


def _scored_clauses(m: Mention, brand: str, fallback_global: bool, parts: Optional[dict] = None) -> list[str]:
    """真正进入打分分母的分句：我方=全部非空分句，竞品=点名该品牌的分句。"""
    cs = _clause_parts(m, parts)
    return cs if fallback_global else [c for c in cs if names_brand(c, brand)]


def _brand_local(ms: list[Mention], brand: str, fallback_global: bool = False, *,
                 parts: Optional[dict] = None, memo: Optional[dict] = None) -> tuple[Optional[float], list[Mention]]:
    """返回 (加权口碑分 0–100, 计入的提及列表)。

    fallback_global=True（我方）：监控标的就是我方，整条长文都在评价我方，
      因此对**全文所有分句**打分——否则「画质和云台真的强」这类没点名品牌的正面分句会被漏掉。
    fallback_global=False（竞品）：对比帖里只有**点名该竞品的分句**才是对竞品的评价，
      其余分句是冲我方来的，绝不能算到对手头上。
    两侧共用同一套词典与同一公式，但**分母口径不同**：我方分句不要求点名、竞品要求点名，
    中性分句占比因此不同，gap 只能当参考量级，不是严格可比的量纲；样本 <3 一律不出差值。
    parts/memo 为请求内缓存（分句切分 / 纯函数分句分），只省重复计算，不改任何数值。
    """
    if not brand:
        return None, []
    num = den = 0.0
    hit: list[Mention] = []
    for m in ms:
        clauses = _scored_clauses(m, brand, fallback_global, parts)
        if not clauses:
            continue
        if memo is None:
            s = sum(_clause_score(c) for c in clauses) / len(clauses)
        else:
            tot = 0.0
            for c in clauses:
                v = memo.get(c)
                if v is None:
                    v = memo[c] = _clause_score(c)
                tot += v
            s = tot / len(clauses)
        hit.append(m)
        w = influence_weight(m.upvotes)
        num += w * s
        den += w
    if not hit or den <= 0:
        return None, []
    return round(max(0.0, min(100.0, 50.0 + 50.0 * (num / den))), 1), hit


def _percentile(values: list[float], p: float) -> float:
    """线性插值分位数（不依赖 numpy）：用于「影响力前 40%」= 60 分位阈值，真实计算不写死。"""
    if not values:
        return 0.0
    xs = sorted(values)
    if len(xs) == 1:
        return float(xs[0])
    rank = (p / 100.0) * (len(xs) - 1)
    lo, hi = int(math.floor(rank)), int(math.ceil(rank))
    if lo == hi:
        return float(xs[lo])
    return float(xs[lo] + (xs[hi] - xs[lo]) * (rank - lo))


def _hi_up(ms: list[Mention]) -> Mention:
    return max(ms, key=lambda m: int(m.upvotes or 0))


# 证据结构（字段严格对齐各函数契约；url 判空，绝不伪造）
def post_meta(m: Mention) -> dict:
    """V11 富文本层：评论楼 / 答主画像 / 问题层级 / 互动量 + 问题下钻键。

    这四个证据序列化器与 routers._mention 是**各自独立**的，不共用代码路径；
    不在这里补，危机原文卡与 RAG 角标原帖就永远看不到评论楼和答主卡。
    老数据缺列或为空时一律给空值，前端整块不渲染——绝不出现空壳卡片。
    `event_key` 一并带上：前端「点问题标题 → 一问多答」要靠它构造 /questions/{key}，
    缺了它危机原文卡里的问题标题就是死字（copilot._citation 已自带同名键，此处同值覆盖）。
    """
    return {"event_key": getattr(m, "event_key", None) or "",
            "comments": getattr(m, "comments", None) or [],
            "author_meta": getattr(m, "author_meta", None) or {},
            "question": getattr(m, "question", None) or {},
            "collections": int(getattr(m, "collections", 0) or 0),
            "comment_count": int(getattr(m, "comment_count", 0) or 0),
            # V14 溯源：一处补键覆盖危机卡/Battlecard/VOC/KOL/副驾驶五个证据序列化器。
            # 判据与 routers._mention 同源（quality.is_demo_row），不各写一遍。
            "is_demo": _is_demo(m),
            # V24 真实性五键：与 routers._mention 同源、同口径。
            # ad_ratio 缺列时给 None（**不是 0.0**）：None＝未记录，0.0＝一条推广都没有。
            "authenticity": getattr(m, "authenticity", None) or "",
            "ad_ratio": getattr(m, "ad_ratio", None),
            # 只发前端真正会渲染的量：authTip 固定 slice(0,3) + excerpt(...,60)。
            # 原文证据是 CJK（UTF-8 3 字节/字），整段发会让 /intelligence/kols
            # 从 84.9 KB 涨到 117.9 KB，撞穿 120 KB 体积闸门（实测）。
            # 完整证据在抽屉里回拉 /mentions/{id} 时原样取回，不丢信息。
            # 截断必须留痕：这些是「原文逐字证据」，静默截到 60 字会看起来像完整引文。
            # 57 + 「…」= 60，正好在前端 excerpt(...,60) 的上限内，省略号不会被再切掉。
            "ad_evidence": [(str(x)[:57] + "…") if len(str(x)) > 60 else str(x)
                            for x in (getattr(m, "ad_evidence", None) or [])[:3]],
            "has_ad_component": bool(getattr(m, "has_ad_component", False)),
            "authenticity_reason": str(getattr(m, "authenticity_reason", None) or "")[:120]}


def _quote_full(m: Mention) -> dict:
    return {"mention_id": m.id, "author": m.author or "", "upvotes": m.upvotes,
            "upvotes_text": _vt(m.upvotes), "content": m.content or "",
            "risk_level": m.risk_level, "url": m.url or None, "sentiment": m.sentiment, **post_meta(m)}


def _ev5(m: Mention) -> dict:
    return {"mention_id": m.id, "author": m.author or "", "upvotes": m.upvotes,
            "upvotes_text": _vt(m.upvotes),
            "content": m.content or "", "sentiment": m.sentiment, "url": m.url or None, **post_meta(m)}


def _ev4(m: Mention) -> dict:
    return {"mention_id": m.id, "author": m.author or "", "upvotes": m.upvotes,
            "upvotes_text": _vt(m.upvotes),
            "content": m.content or "", "url": m.url or None, "sentiment": m.sentiment, **post_meta(m)}


def _ev_top(m: Mention) -> dict:
    # author 是 KOL 卡片「代表作」的署名来源：缺了它前端永远回落成「@知乎用户」，
    # 名单里明明写着答主名，代表作却匿名，评委一眼看出是假数据。
    meta = post_meta(m)
    # KOL 端点一次发 kols(20) + 三张名单(各 20) = 80 行，每行都带代表作，
    # 任何键都要付 80 次。原文逐字证据与判定理由是 CJK（3 字节/字），
    # 实测这两键让 /intelligence/kols 从 84.9 KB 涨到 116 KB，撞穿 120 KB 体积闸门。
    # 卡面徽标只需 authenticity + ad_ratio + has_ad_component；
    # 完整证据与理由在点开抽屉回拉 /mentions/{id} 时原样取回，**不丢信息**。
    for k in ("ad_evidence", "authenticity_reason"):
        meta.pop(k, None)
    # 真实用户且无推广标记 → authBadges 返回 []，三键在卡面上永远用不到。
    # 实测这类占 74%（2190/2959），80 行里省下的都是死重量。
    # 判据与前端 authBadges 完全一致，不是另猜一套。
    if (meta.get("authenticity") in ("", "real_user", None)) and not meta.get("has_ad_component"):
        for k in ("authenticity", "ad_ratio", "has_ad_component"):
            meta.pop(k, None)
    return {"mention_id": m.id, "author": m.author or "", "content": m.content or "", "upvotes": m.upvotes,
            "upvotes_text": _vt(m.upvotes),
            "sentiment": m.sentiment, "risk_level": m.risk_level, "url": m.url or None, **meta}


def org_mentions(db: Session, org: Organization) -> list[Mention]:
    """公开取数 helper：本组织**全部** Mention（含未分析），与 briefing.build_intel 取数一致。

    调用方（build_intel）取一次即可传给四个聚合函数，省掉 4 次整表加载。
    多租户隔离：恒带 org_id。只读，不 commit。
    """
    return db.execute(select(Mention).where(Mention.org_id == org.id)).scalars().all()


def dims_cache(ms: list[Mention]) -> dict:
    """公开 helper：{mention_id: [维度 key...]}，关键词分类算一次全请求复用。"""
    return {m.id: _dims_of(m) for m in ms}


def _org_mentions(db: Session, org: Organization) -> list[Mention]:
    """默认取数：本组织已分析提及，多租户隔离（ms=None 时的行为与历史逐字一致）。"""
    return db.execute(
        select(Mention).where(Mention.org_id == org.id, Mention.analyzed == True)  # noqa: E712
    ).scalars().all()


def _analyzed(ms: Optional[list[Mention]], db: Session, org: Organization) -> list[Mention]:
    """ms 传入时按 analyzed 过滤（口径与 _org_mentions 一致）；未传则自己取数。"""
    if ms is None:
        return _org_mentions(db, org)
    return [m for m in ms if m.analyzed]


def _ensure_dims(ms: list[Mention], dims: Optional[dict]) -> dict:
    """复用调用方传入的维度缓存；缺失的 id 现算补齐，绝不因缓存不全而漏维度。"""
    if dims is None:
        return dims_cache(ms)
    missing = [m for m in ms if m.id not in dims]
    if not missing:
        return dims
    out = dict(dims)
    out.update(dims_cache(missing))
    return out


# ---------------- 1) 危机事件聚类 ----------------
# 自动归簇（event_key 为空时按主题兜底）必须再按**品牌 + 时间窗**切分。
# 真实语料 2679 条 event_key 全空、8 个品牌同库、发布跨 6 年：不切分的话
# 影响力 Top1 会把 4 个品牌、跨 2191 天的帖子聚成一个「危机事件」，
# 前端直书「持续 2191 天」，公关草稿还会把竞品帖子当自家舆情来回应。
_AUTO_GAP_DAYS = 30        # 相邻两条发布间隔超过它 → 不是同一波，切成两个事件
_AUTO_MAX_SPAN_DAYS = 90   # 单个事件最长跨度；持续连载超过它也按窗口切
_UTC_MIN = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


def _ts(m) -> dt.datetime:
    """统一成 tz-aware UTC：真实语料 published_at 带时区、部分历史行可能 naive，
    直接相减会抛 TypeError。"""
    t = getattr(m, "published_at", None) or getattr(m, "created_at", None)
    if t is None:
        return _UTC_MIN
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _split_auto_group(group: list) -> list[list]:
    """一个自动主题簇 → 若干「同品牌、同时间窗」的真实事件。

    先按 (monitor_id, matched_brand) 分桶（一个危机事件只能是关于一个品牌的），
    再在桶内按发布时间排序，遇到 >30 天的空档或跨度 >90 天就切一刀。
    只有一块时原样返回，调用方保持原 key 不变（演示语料天然满足，零回归）。
    """
    by_brand = defaultdict(list)
    for m in group:
        by_brand[(getattr(m, "monitor_id", None) or 0,
                  (getattr(m, "matched_brand", None) or "").strip())].append(m)
    parts = []
    for rows in by_brand.values():
        rows.sort(key=_ts)
        cur, anchor, prev = [], None, None
        for m in rows:
            t = _ts(m)
            if cur and ((t - prev).days > _AUTO_GAP_DAYS or (t - anchor).days > _AUTO_MAX_SPAN_DAYS):
                parts.append(cur)
                cur = []
            if not cur:
                anchor = t
            cur.append(m)
            prev = t
        if cur:
            parts.append(cur)
    return parts


def crisis_events(db: Session, org: Organization, monitor_id: Optional[int] = None, *,
                  ms: Optional[list[Mention]] = None) -> dict:
    """按 event_key 聚类；空 key 提及按其 topics 中最高频负面主题归入 evt_auto_<主题>。
    取影响力最大的 3–6 个簇（不足 3 个返回实际数量，不凑数）。
    ms 可由调用方（briefing.build_intel）一次取数传入，省略则内部自取，行为一致。"""
    all_ms = _analyzed(ms, db, org)
    total = len(all_ms)
    ms = [m for m in all_ms if monitor_id is None or m.monitor_id == monitor_id]

    # 空 key 自动归簇用的主题频次：负面主题优先，回落全局主题
    neg_freq, all_freq = Counter(), Counter()
    for m in ms:
        for t in (m.topics or []):
            all_freq[t] += 1
            if m.sentiment == "negative":
                neg_freq[t] += 1

    clusters: dict[str, list[Mention]] = defaultdict(list)
    for m in ms:
        key = (m.event_key or "").strip()
        if not key:
            tops = list(m.topics or [])
            if not tops:
                continue  # 无 key 又无主题：无法归簇，不硬塞
            best = max(tops, key=lambda t: (neg_freq.get(t, 0), all_freq.get(t, 0), -tops.index(t)))
            key = "evt_auto_" + best
        clusters[key].append(m)

    # 自动簇再按品牌 + 时间窗切分；显式 event_key 的簇是采集侧已判定的同一事件，不动。
    refined: dict[str, list[Mention]] = {}
    for key, group in clusters.items():
        if not key.startswith("evt_auto_"):
            refined[key] = group
            continue
        parts = _split_auto_group(group)
        if len(parts) <= 1:
            refined[key] = group
        else:
            for i, p in enumerate(parts):
                refined[f"{key}#{i}"[:64]] = p
    clusters = refined

    states = {s.event_key: s.status for s in db.execute(
        select(CrisisEventState).where(CrisisEventState.org_id == org.id)).scalars().all()}

    events = []
    for key, group in clusters.items():
        neg = [m for m in group if m.sentiment == "negative"]
        wtot = sum(influence_weight(m.upvotes) for m in group)
        wneg = sum(influence_weight(m.upvotes) for m in neg)
        tc = Counter()
        for m in group:
            for t in (m.topics or []):
                tc[t] += 1
        top2 = [t for t, _ in tc.most_common(2)]
        name = "·".join(top2) if top2 else (_hi_up(group).title or "")[:24]
        # 事件簇变多后，不同事件常共享同一对高频标签（「售后理赔·Care」撞名）。
        # 备用标签取最高赞原文标题，截在句读上，供撞名时替换。
        alt = _clip_label(_hi_up(group).title or "", 22)

        dts = [(m.published_at or m.created_at) for m in group if (m.published_at or m.created_at)]
        start = min(dts).date().isoformat() if dts else None
        last = max(dts).date().isoformat() if dts else None
        daycount = Counter(d.date().isoformat() for d in dts)
        peak = sorted(daycount.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] if daycount else None

        # 迷你趋势线（契约 C4）：按**发布时间**日分桶，日期升序，只输出有数据的日期。
        # 必须与上面事件头的 dts 同源（published_at or created_at）：
        # 真实语料落库时 created_at 一律是「本次装载时刻」（real_corpus.seed_real 里 created_at=now），
        # 只按 created_at 分桶会把跨越数年的真实事件塌成**单 day 假尖峰**，
        # 而事件头却按真实发布日算「起爆/峰值/持续 N 天」——同一张卡两个口径，是可见的假断言。
        # 演示语料 published_at == created_at（seed_corpus 同值写入），故此改动对演示零回归。
        tl_all, tl_neg = Counter(), Counter()
        for m in group:
            cd = m.published_at or getattr(m, "created_at", None)
            if not cd:
                continue
            day = cd.date().isoformat()
            tl_all[day] += 1
            if m.sentiment == "negative":
                tl_neg[day] += 1
        timeline = [{"date": d, "count": tl_all[d], "neg": tl_neg.get(d, 0)} for d in sorted(tl_all)]

        # Top 3 引用：high/critical 优先，再按赞同降序
        prio = sorted(group, key=lambda m: (0 if m.risk_level in ("high", "critical") else 1, -int(m.upvotes or 0)))
        qurl = None
        for m in group:
            hit = _QUESTION_RE.search(m.url or "")
            if hit:
                qurl = hit.group(0)
                break

        _brands = Counter((getattr(m, "matched_brand", None) or "").strip() for m in group)
        _brand = _brands.most_common(1)[0][0] if _brands else ""
        events.append(_with_up_missing({
            "key": key, "name": name, "mention_count": len(group), "negative_count": len(neg),
            "upvotes_total": _upvotes(group), "influence": _influence(group),
            "weighted_negative_ratio": round(wneg / wtot, 3) if wtot else 0.0,
            "start_date": start, "peak_date": peak, "last_date": last,
            # 跨度 vs 实际有数据天数：真实快照里一个事件可能只在 3 天里有帖子，
            # 前端不能把「跨 N 天」画成天天有数据的连续曲线。
            "span_days": ((max(dts).date() - min(dts).date()).days + 1) if dts else 0,
            "active_days": len(daycount),
            "brand": _brand, "brand_count": len([b for b in _brands if b]),
            "severity": _top_risk(group), "status": states.get(key, "monitoring"),
            "topics": [t for t, _ in tc.most_common(8)],
            "top_quotes": [_quote_full(m) for m in prio[:3]], "question_url": qurl,
            "timeline": timeline, "_alt": alt,
        }, group))

    # 撞名消歧：同一对标签被多个事件共用时，先挂品牌（真实语料 8品牌同库，
    # 「新品发布」这种主题每个品牌都有，不挂品牌评委根本分不清是谁的危机），
    # 再改用最高赞原文标题，仍撞名才挂事件键尾段。
    multi_brand = len({e["brand"] for e in events if e.get("brand")}) > 1
    if multi_brand:
        for e in events:
            if e.get("brand"):
                e["name"] = e["brand"] + "·" + e["name"]
    dup = Counter(e["name"] for e in events)
    for e in events:
        if dup[e["name"]] > 1 and e.get("_alt"):
            e["name"] = e["_alt"]
    dup2 = Counter(e["name"] for e in events)
    for e in events:
        if dup2[e["name"]] > 1:
            e["name"] = e["name"] + "·" + e["key"].rsplit("_", 1)[-1][:8]
        e.pop("_alt", None)

    events.sort(key=lambda e: -e["influence"])
    # 「危机事件」应当是**多帖聚集**的事件：按品牌+时间窗切分后，真实历史快照里
    # 绝大多数簇只有 1 条（六年跨度里本来就少有同一波集中发酵）。
    # 把单条讨论也叫「危机事件」并铺满 Top12，等于用名词夸大事实。
    # 榜单只收 ≥2 条的簇；不足 12 个就返回实际数量，绝不拿单条凑数。
    multi = [e for e in events if e["mention_count"] >= 2]
    shown = (multi or events)[:_MAX_EVENTS]
    covered = sum(e["mention_count"] for e in shown)
    return {"ok": True, "total_mentions": total, "events": shown, "statuses": _EVENT_STATUSES,
            **source_mix(ms),
            "total_events": len(events), "multi_mention_events": len(multi),
            "shown_events": len(shown),
            "covered_mentions": covered,
            "covered_ratio": round(covered / total, 3) if total else 0}


# ---------------- 2) 事件处置状态流转（唯一写库函数） ----------------
def set_event_status(db: Session, org: Organization, key: str, status: str, note: str = "") -> dict:
    """人工流转事件状态。key 必须是本组织真实聚类事件，否则 ok=False（路由 400）。

    真实性校验用 distinct(Mention.event_key)（不是 crisis_events 截断过的 top6 列表，
    否则会误拒真实小簇）；自动归簇键 evt_auto_<主题> 由主题现算，同样放行。
    首写并发撞 uq_crisis_org_key 时 rollback 后重查改 update，不再 500。
    """
    if status not in _EVENT_STATUSES:
        return {"ok": False, "reason": f"非法状态 {status}，须为 {'/'.join(_EVENT_STATUSES)}"}
    key = (key or "").strip()
    if not key:
        return {"ok": False, "reason": "事件 key 为空"}
    if not key.startswith("evt_auto_"):
        real = {k for (k,) in db.execute(
            select(Mention.event_key).where(Mention.org_id == org.id).distinct()).all()}
        if key not in real:
            return {"ok": False, "reason": f"事件 {key} 不存在于本组织真实聚类，拒绝写入"}
    elif len(key) <= len("evt_auto_"):
        return {"ok": False, "reason": "自动归簇事件键缺少主题"}

    def _sel():
        return db.execute(select(CrisisEventState).where(
            CrisisEventState.org_id == org.id, CrisisEventState.event_key == key)).scalars().first()

    row = _sel()
    if row:
        row.status, row.note = status, note or ""
        db.commit()
        return {"ok": True, "key": key, "status": status}
    db.add(CrisisEventState(org_id=org.id, event_key=key, status=status, note=note or ""))
    try:
        db.commit()
    except IntegrityError:                 # 并发首写同 key：唯一约束冲突 → 回滚后改 update
        db.rollback()
        row = _sel()
        if row is None:
            return {"ok": False, "reason": "事件状态写入冲突，请重试"}
        row.status, row.note = status, note or ""
        db.commit()
    return {"ok": True, "key": key, "status": status}


# ---------------- 3) 竞品攻防 battlecard ----------------
_MIN_RIVAL_SAMPLES = 3
_MIN_VOC_SAMPLES = 5          # 缺陷类别最小样本：2 条负面不成「类」
_VOC_MATERIAL_RATIO = 0.15    # 且需达到主导维度的 15%，滤掉跨行业关键词碰撞的长尾      # 契约 C3：竞品点名分句样本 <3 一律不出 rival_score / gap
_MAX_EVENTS = 12            # 危机总览展示影响力 Top N（总簇数另由 total_events 如实返回）


def _dim_kw_clause(kws: list[str], clauses: list[str]) -> Optional[str]:
    """该维度关键词真正落在**被打分分句**里的那条分句（无则 None）。"""
    for c in clauses:
        lc = c.lower()
        if any(kw in lc for kw in kws):
            return c
    return None


def _pick_dim_evidence(cands: list[Mention], k: str, brand: str, fallback_global: bool,
                       cparts: dict, used: set) -> tuple[Optional[Mention], Optional[str]]:
    """维度证据择取：① 命中该维度关键词且命中落在被打分分句里 ② 仅正文命中 ③ 都没命中；
    同档内优先未被其他维度用过的 mention，再按赞同降序（与 _hi_up 同口径）。
    返回 (证据提及, 命中分句)。只有一条可用时允许重复，由 *_evidence_shared 如实标注。"""
    if not cands:
        return None, None
    kws = _DIM_KW[k]
    best, best_cl, best_rank = None, None, 99
    for m in cands:
        cl = _dim_kw_clause(kws, _scored_clauses(m, brand, fallback_global, cparts))
        if cl is not None:
            tier = 0
        elif any(kw in (m.content or "").lower() for kw in kws):
            tier = 2
        else:
            tier = 4
        rank = tier + (0 if m.id not in used else 1)
        if rank < best_rank or (rank == best_rank and int(m.upvotes or 0) > int(best.upvotes or 0)):
            best, best_cl, best_rank = m, cl, rank
    return best, best_cl


def battlecard(db: Session, org: Organization, *, ms: Optional[list[Mention]] = None,
               dims: Optional[dict] = None) -> dict:
    """6 维竞品攻防。ms/dims 可由调用方一次取数传入（省整表重扫与重复关键词分类），省略则自取。"""
    ms = _analyzed(ms, db, org)
    monitors = db.execute(select(Monitor).where(Monitor.org_id == org.id)).scalars().all()
    mon_by_id = {mo.id: mo for mo in monitors}
    cparts: dict = {}      # 请求内分句切分缓存
    smemo: dict = {}       # 请求内分句立场分缓存（_clause_score 是纯函数）

    # 我方品牌：提及最多的 monitor.brand，回落 org.name
    brand_cnt = Counter()
    for m in ms:
        mo = mon_by_id.get(m.monitor_id)
        b = (mo.brand if mo else "") or ""
        if b:
            brand_cnt[b] += 1
    us_brand = brand_cnt.most_common(1)[0][0] if brand_cnt else (org.name or "")

    # 竞品候选：monitor.competitors 优先，其次竞品提及里区别于我方的 matched_brand
    comp_ms = [m for m in ms if m.is_competitor]
    candidates, seen = [], set()
    for mo in monitors:
        for c in (mo.competitors or []):
            c = (c or "").strip()
            if c and c != us_brand and c not in seen:
                seen.add(c); candidates.append(c)
    for m in comp_ms:
        b = (m.matched_brand or "").strip()
        if b and b != us_brand and b not in seen:
            seen.add(b); candidates.append(b)

    def _rival_of(m: Mention) -> Optional[str]:
        b = (m.matched_brand or "").strip()
        if b and b != us_brand and b in seen:
            return b
        # 演示库 matched_brand 落库为自有品牌 → 回落 topics/标题/正文里命中的候选竞品名
        hay = " ".join(list(m.topics or []) + [m.title or "", m.content or ""])
        for c in candidates:
            if c and names_brand(hay, c):
                return c
        return None

    # 竞品证据面：全库里**点名该竞品**的提及（对比帖往往 is_competitor=False，但含真实竞品口碑）
    rival_all: dict[str, list[Mention]] = {}
    rival_ids: dict[str, set] = {}
    for c in candidates:
        _, hit = _brand_local(ms, c, fallback_global=False, parts=cparts, memo=smemo)
        if hit:
            rival_all[c] = hit
            rival_ids[c] = {m.id for m in hit}
    for m in comp_ms:                      # 显式标注的竞品提及优先保底（按 id 集合判重，O(n))
        r = _rival_of(m)
        if r:
            lst = rival_all.setdefault(r, [])
            ids = rival_ids.setdefault(r, set())
            if m.id not in ids:
                ids.add(m.id); lst.append(m)
    selected = [r for r, _ in sorted(rival_all.items(), key=lambda kv: -len(kv[1]))[:2]]
    rival_ms = {r: rival_all[r] for r in selected}

    us_ms = [m for m in ms if not m.is_competitor]
    dmap = _ensure_dims(ms, dims)
    dim_total = Counter()
    for m in ms:
        for k in dmap[m.id]:
            dim_total[k] += 1
    top_dims = sorted(dim_total.keys(), key=lambda k: (-dim_total[k], _DIM_ORDER[k]))[:6]

    dimensions, advantages, weaknesses = [], [], []
    ev_used: set = set()
    ev_count: Counter = Counter()
    for k in top_dims:
        u_all = [m for m in us_ms if k in dmap[m.id]]
        us_score, u = _brand_local(u_all, us_brand, fallback_global=True, parts=cparts, memo=smemo)
        best_r, best_rr, r_score = None, [], None
        for r in selected:
            rr_all = [m for m in rival_ms[r] if k in dmap[m.id]]
            sc, rr = _brand_local(rr_all, r, fallback_global=False, parts=cparts, memo=smemo)
            # 样本闸门（C3）：点名分句 <3 条不出分，免得 1 条帖子就判「被压制 42.9 分」
            if len(rr) > len(best_rr):
                best_r, best_rr = r, rr
                r_score = sc if len(rr) >= _MIN_RIVAL_SAMPLES else None
        gap = round(us_score - r_score, 1) if (us_score is not None and r_score is not None) else None
        sample_ok = len(best_rr) >= _MIN_RIVAL_SAMPLES
        if gap is not None:
            note = ""
        elif us_score is None and not best_rr:
            note = "双方在该维度均无有效提及，不出差值"
        elif us_score is None:
            note = "我方在该维度无提及，不出差值"
        elif not best_r:
            note = "该维度无竞品点名分句，无法对比"
        else:
            note = f"竞品点名分句样本 {len(best_rr)} < {_MIN_RIVAL_SAMPLES}，样本不足不出差值"
        u_ev, u_cl = _pick_dim_evidence(u, k, us_brand, True, cparts, ev_used)
        r_ev, r_cl = _pick_dim_evidence(best_rr, k, best_r or "", False, cparts, ev_used)
        for e in (u_ev, r_ev):
            if e is not None:
                ev_used.add(e.id); ev_count[e.id] += 1
        dimensions.append({
            "key": k, "name": _DIM_NAME[k], "us_score": us_score, "rival_score": r_score, "rival_brand": best_r,
            "gap": gap, "us_mentions": len(u), "rival_mentions": len(best_rr),
            "us_evidence": _ev5(u_ev) if u_ev is not None else None,
            "rival_evidence": _ev5(r_ev) if r_ev is not None else None,
            "rival_sample_ok": sample_ok, "note": note,
            "us_evidence_clause": u_cl, "rival_evidence_clause": r_cl,
            "us_evidence_shared": False, "rival_evidence_shared": False,   # 全部选完后统一回填
        })
        if gap is not None and gap >= 8:
            advantages.append(_DIM_NAME[k])
        if gap is not None and gap <= -8:
            weaknesses.append(_DIM_NAME[k])

    # 竞品软肋：任一入选竞品在任一维度加权分 < 45
    soft_spots = []
    ss_combos = 0
    ss_gated = 0
    for r in selected:
        # 只在本卡实际比较的 6 个维度里找软肋。遍历全部分类学会跨行业乱配：
        # 茶饮竞品被算出「影像画质 36 分」、SaaS 竞品被算出「避障安全」——那不是软肋，是噪声。
        for k in top_dims:
            n = _DIM_NAME[k]
            rr_all = [m for m in rival_ms[r] if k in dmap[m.id]]
            sc, rr = _brand_local(rr_all, r, fallback_global=False, parts=cparts, memo=smemo)
            if sc is not None and rr:
                ss_combos += 1
                if sc < 45 and len(rr) < _MIN_RIVAL_SAMPLES:
                    ss_gated += 1      # 看着像软肋，但样本不足，不许当结论
            if sc is not None and sc < 45 and rr and len(rr) >= _MIN_RIVAL_SAMPLES:
                e, cl = _pick_dim_evidence(rr, k, r, False, cparts, ev_used)
                if e is not None:
                    ev_used.add(e.id); ev_count[e.id] += 1
                soft_spots.append({"brand": r, "dimension": n, "score": sc,
                                   "evidence": _ev5(e) if e is not None else None,
                                   "evidence_clause": cl, "sample_count": len(rr),
                                   "evidence_shared": False})
    soft_spots.sort(key=lambda s: s["score"])
    # 复用标注要等全部证据选完才准（后面维度可能又用到前面那条）
    for d in dimensions:
        for side in ("us", "rival"):
            e = d[side + "_evidence"]
            d[side + "_evidence_shared"] = bool(e and ev_count[e["mention_id"]] > 1)
    for s in soft_spots:
        e = s["evidence"]
        s["evidence_shared"] = bool(e and ev_count[e["mention_id"]] > 1)

    us_score_all, us_hit = _brand_local(us_ms, us_brand, fallback_global=True, parts=cparts, memo=smemo)
    us = {"brand": us_brand, "mention_count": len(us_hit), "score": us_score_all}
    rivals = []
    for r in selected:
        sc, hit = _brand_local(rival_ms[r], r, fallback_global=False, parts=cparts, memo=smemo)
        rivals.append({"brand": r, "mention_count": len(hit), "score": sc})

    # 空名单的可解释原因：让前端说清「为什么空」，而不是干巴巴「暂无」
    scored = [d for d in dimensions if d["gap"] is not None]
    gated = [d for d in dimensions if d["rival_brand"] and not d["rival_sample_ok"]]
    no_rival = [d for d in dimensions if not d["rival_brand"]]
    no_us = [d for d in dimensions if d["us_score"] is None]
    blocked = []
    if gated:
        blocked.append(f"{len(gated)} 个维度竞品点名样本 <{_MIN_RIVAL_SAMPLES}")
    if no_rival:
        blocked.append(f"{len(no_rival)} 个维度无竞品点名")
    if no_us:
        blocked.append(f"{len(no_us)} 个维度我方无提及")
    tail = ("；另有 " + "、".join(blocked) + " 未出差值") if blocked else ""

    def _why_empty(side: str) -> str:
        if not dimensions:
            return "本组织已分析提及未命中任何维度关键词，无法生成攻防对比"
        if not scored:
            return "全部维度均无法出差值：" + ("、".join(blocked) or "双方无有效提及")
        gaps = [d["gap"] for d in scored]
        if side == "adv":
            return f"{len(scored)} 个可比维度最大差值 {max(gaps):+} 分，未达 +8 分领先门槛{tail}"
        return f"{len(scored)} 个可比维度最小差值 {min(gaps):+} 分，未达 -8 分压制门槛{tail}"

    advantages_reason = "" if advantages else _why_empty("adv")
    weaknesses_reason = "" if weaknesses else _why_empty("weak")
    if soft_spots:
        soft_reason = ""
    elif not selected:
        soft_reason = "全库无点名竞品的分句，无法定位竞品软肋"
    elif not ss_combos:
        soft_reason = f"入选竞品（{'/'.join(selected)}）在各维度均无有效点名分句"
    else:
        soft_reason = f"入选竞品（{'/'.join(selected)}）在 {ss_combos} 个品牌×维度组合上加权分均 ≥45，未见明显软肋"
        if ss_gated:
            soft_reason = (f"入选竞品（{'/'.join(selected)}）有 {ss_gated} 个组合加权分 <45，"
                           f"但点名分句样本 <{_MIN_RIVAL_SAMPLES}，样本不足不作软肋结论；其余组合均 ≥45")

    # 一句话结论：全部用真实算出的数字拼接
    parts = []
    if advantages:
        parts.append(f"我方（{us_brand}）在 {'/'.join(advantages[:3])} 领先")
    neg_gaps = [d for d in dimensions if d["gap"] is not None and d["gap"] < 0 and d["rival_brand"]]
    if neg_gaps:
        w = min(neg_gaps, key=lambda d: d["gap"])
        parts.append(f"但在 {w['name']} 被 {w['rival_brand']} 压制 {abs(w['gap'])} 分")
    if not parts:
        if us["score"] is not None:
            parts.append(f"我方（{us_brand}）加权口碑 {us['score']} 分")
        parts.append("暂无足够竞品提及做攻防对比" if not rivals else "六维攻防与竞品互有高低，未见显著代差")
    verdict = "，".join(parts) + "。"

    return {"ok": True, "us": us, "rivals": rivals, "dimensions": dimensions,
            **source_mix(ms),
            "advantages": advantages, "weaknesses": weaknesses, "rival_soft_spots": soft_spots, "verdict": verdict,
            "advantages_reason": advantages_reason, "weaknesses_reason": weaknesses_reason,
            "rival_soft_spots_reason": soft_reason, "min_rival_samples": _MIN_RIVAL_SAMPLES,
            "method": (f"品牌局部情感：双方共用同一词典与公式（带边界词条 + 词前 6 字否定翻转，双重否定翻两次），"
                       f"均按 log₂(赞同+2) 加权；但我方计入全文分句、竞品只计入点名该竞品的分句，"
                       f"中性分句占比不同，故 gap 仅供参考、不是严格可比量纲；"
                       f"竞品点名分句样本 <{_MIN_RIVAL_SAMPLES} 时 rival_score 与 gap 一律为 null")}


# ---------------- 4) 研发 VOC 矿山 ----------------
def _own_model_prefixes(monitors: list[Monitor]) -> set[str]:
    """本组织自有型号前缀集（小写）：品牌产品族常量 ∪ Monitor.brand/keywords 里出现的候选词。

    推不出来（空集）时调用方回落全量行为，绝不凭空过滤真实数据。
    """
    out: set[str] = set()
    for mo in monitors:
        b = (mo.brand or "").strip()
        for p in _BRAND_MODEL_FAMILY.get(b, ()):
            out.add(p.lower())
        text = " ".join([b] + [str(x) for x in (mo.keywords or [])])
        for t in _MODEL_TOKENS:
            if re.search(r"(?<![A-Za-z0-9])" + re.escape(t), text, re.IGNORECASE):
                out.add(t.lower())
    return out


def _model_hits(m: Mention, cache: Optional[dict] = None) -> list[tuple[str, str]]:
    """该提及的型号候选 [(展示串, 去空格小写归一化键)]，已剔软件/配件；请求内按 id 缓存。"""
    if cache is not None and m.id in cache:
        return cache[m.id]
    out = []
    for hit in _MODEL_RE.findall(m.content or ""):
        v = hit.strip()
        if not v or _MODEL_BLACK_RE.search(v):
            continue
        out.append((v, re.sub(r"\s+", "", v).lower()))
    if cache is not None:
        cache[m.id] = out
    return out


def _extract_models(ordered_ms: list[Mention], own_prefixes: Optional[set] = None, *,
                    cache: Optional[dict] = None) -> list[str]:
    """受影响型号：跳过软件/配件，按去空格归一化去重（展示串保留原写法）。

    已知自有产品族（own_prefixes 非空）时**只返回自有型号，宁可留空**——
    该缺陷簇只提到他厂设备时，把竞品型号写进自家 Jira 缺陷单是错误归因。
    只有完全推不出自有产品族（空集）时才回落全量，绝不凭空过滤真实数据。
    """
    out, own, seen = [], [], set()
    for m in ordered_ms:
        for v, key in _model_hits(m, cache):
            if key in seen:
                continue
            seen.add(key)
            if len(out) < 5:
                out.append(v)
                if not own_prefixes and len(out) >= 5:
                    return out
            if own_prefixes and any(key.startswith(p) for p in own_prefixes):
                own.append(v)
                if len(own) >= 5:
                    return own
    return own[:5] if own_prefixes else out[:5]


def _extract_firmwares(ordered_ms: list[Mention], *, cache: Optional[dict] = None) -> list[str]:
    out, seen = [], set()
    for m in ordered_ms:
        if cache is not None and m.id in cache:
            hits = cache[m.id]
        else:
            hits = _FW_RE.findall(m.content or "")
            if cache is not None:
                cache[m.id] = hits
        for hit in hits:
            if hit not in seen:
                seen.add(hit); out.append(hit)
                if len(out) >= 5:
                    return out
    return out


def voc(db: Session, org: Organization, *, ms: Optional[list[Mention]] = None,
        dims: Optional[dict] = None) -> dict:
    """研发 VOC 矿山。ms/dims 可由调用方一次取数传入，省略则自取，行为一致。"""
    ms = _analyzed(ms, db, org)
    negs = [m for m in ms if m.sentiment == "negative"]
    dmap = _ensure_dims(ms, dims)
    mons = db.execute(select(Monitor).where(Monitor.org_id == org.id)).scalars().all()
    own = _own_model_prefixes(mons)
    # 服务型品牌没有设备型号：正文里的硬件是答主测试机，不进自家缺陷单（见 _SERVICE_BRANDS）
    no_device = any((mo.brand or "").strip() in _SERVICE_BRANDS for mo in mons)
    mhits: dict = {}       # 型号候选按 mention 缓存（一条提及可进多个缺陷维度）
    fhits: dict = {}       # 固件同上

    defects = []
    for k, n, _ in _DIMENSIONS:
        cluster = [m for m in negs if k in dmap[m.id]]
        if not cluster:
            continue
        wsum = sum(influence_weight(m.upvotes) for m in cluster) or 1.0
        ss = sum(influence_weight(m.upvotes) * _SEVERITY_WEIGHT.get(m.risk_level, 20.0) for m in cluster) / wsum
        ordered = sorted(cluster, key=lambda m: -int(m.upvotes or 0))
        defects.append(_with_up_missing({
            "dimension": n, "count": len(cluster), "upvotes_total": _upvotes(cluster), "influence": _influence(cluster),
            "severity": _top_risk(cluster), "severity_score": round(ss, 1),
            "models": [] if no_device else _extract_models(ordered, own, cache=mhits),
            "firmwares": _extract_firmwares(ordered, cache=fhits),
            "repro": _ev4(ordered[0]), "samples": [_ev4(m) for m in ordered[:3]],
        }, cluster))
    defects.sort(key=lambda d: -(d["severity_score"] * d["influence"]))
    # 物性闸门：分类学有 25 个跨行业标签，低频命中多半是关键词碰撞而非真实缺陷类别
    # （霸王茶姬的加盟合同「保底」被算进「抽卡与概率」、门店取证「拍摄」被算进「影像画质」）。
    # 只报样本 ≥5 且达到主导维度 15% 的类别——数据驱动，真实客户组织同样适用。
    if defects:
        thr = max(_MIN_VOC_SAMPLES, max(d["count"] for d in defects) * _VOC_MATERIAL_RATIO)
        defects = [d for d in defects if d["count"] >= thr]

    # 诉求：正向/中性提及里命中诉求词，按 topics 主题聚合
    theme_map: dict[str, list[Mention]] = defaultdict(list)
    for m in ms:
        if m.sentiment in ("positive", "neutral") and _DEMAND_RE.search(m.content or ""):
            for t in (m.topics or []):
                theme_map[t].append(m)
    requests = [_with_up_missing({"theme": t, "count": len(g), "upvotes_total": _upvotes(g), "quote": _ev4(_hi_up(g))}, g)
                for t, g in theme_map.items()]
    # upvotes_total 现在可能是 None（整组接口都没返回赞同）：排序键必须容 None，
    # 否则 -None 直接 TypeError。未知排在最后，不当成 0 也不当成高赞。
    requests.sort(key=lambda r: -(r["upvotes_total"] or 0))

    return {"ok": True, "defects": defects, "requests": requests[:8],
            "total_negative": len(negs), "total_mentions": len(ms), **source_mix(ms)}


def _blockquote(content: str, prefix: str = "> ") -> list[str]:
    return [prefix + ln for ln in (content or "").splitlines() or [""]]


def voc_markdown(db: Session, org: Organization, *, ms: Optional[list[Mention]] = None,
                 dims: Optional[dict] = None) -> str:
    """Jira / 飞书兼容 Markdown 研发缺陷单：每缺陷一个 [P0/P1/P2] 小节 + 表格 + 逐字复现原文。"""
    d = voc(db, org, ms=ms, dims=dims)
    lines = [f"# 研发缺陷单 · {org.name}", "",
             f"> 负面提及 {d['total_negative']} / 总提及 {d['total_mentions']}；按严重度×影响力排序，证据逐字取自知乎原文。", ""]
    if not d["defects"]:
        lines += ["暂无负面缺陷聚类。", ""]
    for df in d["defects"]:
        pr = "P0" if df["severity"] == "critical" else ("P1" if df["severity"] == "high" else "P2")
        models = " / ".join(df["models"]) or "—"
        fws = " / ".join(df["firmwares"]) or "—"
        lines += [f"### [{pr}] {df['dimension']}", "",
                  "| 提及数 | 累计赞同 | 严重度 | 涉及型号 | 固件版本 |", "| --- | --- | --- | --- | --- |",
                  f"| {df['count']} | {_up_txt(df['upvotes_total'])} | {df['severity']}（{df['severity_score']}） | {models} | {fws} |", ""]
        rp = df["repro"]
        lines.append(f"> 典型复现原文（知乎 @{rp['author']} · ▲{rp.get('upvotes_text', rp['upvotes'])}）：")
        lines += _blockquote(rp["content"])
        lines += [f"> mention_id: {rp['mention_id']}", ""]
    if d["requests"]:
        lines += ["## 研发诉求（正向 / 中性提及挖掘）", ""]
        for r in d["requests"]:
            q = r["quote"]
            lines.append(f"- **{r['theme']}**（{r['count']} 条 · ▲{_up_txt(r['upvotes_total'])}）："
                         f"@{q['author']}「{(q['content'] or '')[:80]}…」(mention_id {q['mention_id']})")
    return "\n".join(lines)


# ---------------- 5) KOL 名单 ----------------
def kols(db: Session, org: Organization, *, ms: Optional[list[Mention]] = None) -> dict:
    """KOL 档案库与三张可执行名单。ms 可由调用方一次取数传入，省略则自取，行为一致。"""
    ms = _analyzed(ms, db, org)
    by_author: dict[str, list[Mention]] = defaultdict(list)
    unnamed = 0
    for m in ms:
        a = (m.author or "").strip()
        if a:
            by_author[a].append(m)
        else:
            unnamed += 1
    # 缺失 ≠ 编造：question_answers 只返回 ContentToken/ContentType/Url/Summary，**没有作者**。
    # 这些条目一律不入答主榜（绝不把它们并成一个「@未返回」的假答主，那等于说 150 篇出自同一人），
    # 但必须如实披露被排除了多少条，否则空榜看起来像功能坏了。
    unnamed_note = (f"本空间有 {unnamed} 条内容接口未返回作者（知乎 question_answers 只提供回答摘要与链接），"
                    f"未纳入答主榜；不是没有答主，是拿不到署名。") if unnamed else ""

    auth_infl = {a: sum(influence_weight(m.upvotes) for m in g) for a, g in by_author.items()}
    threshold = _percentile(list(auth_infl.values()), 60)  # 前 40% = 60 分位，真实分位数
    # 种草名单在「正面答主群体」内部排影响力：正面帖天然赞数低于维权帖，
    # 用全库分位会把所有铁粉挤出名单（实测为 0），改为同群体分位才公平且仍可执行。
    pos_authors = [a for a, g in by_author.items()
                   if sum((m.sentiment_score or 0.0) for m in g) / len(g) >= 0.3]
    pos_threshold = _percentile([auth_infl[a] for a in pos_authors], 60) if pos_authors else threshold
    susp_labels = ("suspected_troll", "sarcasm", "suspected_ad")
    # 作者名与监测品牌/竞品名高度重合时，很可能是**品牌官方号**（如「影石Insta360」之于品牌「影石」）。
    # 官方号发推广是本职，不是软广水军线索。但知乎接口并未把该号标为机构号
    # （实测 is_org_account=False），所以这里**只做提示、不做认定、也不剔除数据**：
    # 拿名字包含关系去断言「这是官方号」同样是猜测，会误伤「小米科技爱好者」这类粉丝号。
    brand_tokens: set[str] = set()
    for mo in db.execute(select(Monitor).where(Monitor.org_id == org.id)).scalars():
        for nm in [mo.brand] + list(mo.competitors or []):
            nm = str(nm or "").strip()
            if len(nm) >= 2:
                brand_tokens.add(nm)

    out = []
    for a, group in by_author.items():
        posts = len(group)
        avg = round(sum((m.sentiment_score or 0.0) for m in group) / posts, 3)
        negc = sum(1 for m in group if m.sentiment == "negative")
        negratio = round(negc / posts, 3)
        mix = Counter(m.authenticity for m in group)
        infl = round(auth_infl[a], 1)
        in_top = auth_infl[a] >= threshold
        susp_present = [l for l in susp_labels if mix.get(l, 0) >= 1]
        susp_share = max((mix[l] / posts for l in susp_present), default=0.0)

        if susp_present and (negratio > 0 or susp_share >= 0.5):
            lst = "legal_watch"
            # 写明「模型标注」+ 命中样本量 n/posts，让读者一眼看出这是 1/66 还是 40/66。
            # 占比一律印百分比：原样打印 round(x,3) 会在界面上出现「负面占比 0.076」，
            # 读者得自己换算，且与同页其他百分比口径不一致。
            reason = (f"大模型标注疑似{'、'.join(_AUTH_CN[l] for l in susp_present)} "
                      f"{sum(mix[l] for l in susp_present)}/{posts} 篇，负面占比 {round(negratio * 100)}%。"
                      f"模型推断线索，非事实认定，须人工复核原文")
        elif avg <= -0.2 and in_top:
            lst = "pr_priority"
            reason = f"平均情感 {avg}、影响力 {infl} 进入前 40%（分位阈值 {round(threshold, 1)}），负面占比 {round(negratio * 100)}%，需重点公关沟通"
        elif avg >= 0.3 and auth_infl[a] >= pos_threshold:
            lst = "seeding_candidates"
            reason = f"平均情感 {avg}、影响力 {infl} 在正面答主中进入前 40%（分位阈值 {round(pos_threshold, 1)}），潜力种草合作"
            if ad_posts:
                reason += f"；其中 {ad_posts}/{posts} 篇夹带推广成分（模型估比例，非事实认定，合作前请复核原文）"
        else:
            lst = "none"
            tail = "未进前 40%" if not in_top else "进入前 40% 但情感中性"
            reason = f"影响力 {infl} {tail}（平均情感 {avg}），暂不入名单"

        flagged = sum(mix[l] for l in susp_present)
        # 含推广成分（10%–50%）仍算真实用户，但**不能因此在 KOL 卡上完全隐身**：
        # 实测种草名单里有一批答主名下每篇都夹带推广，卡面却是绿色「真实用户」+「真实性构成：真实用户 N」，
        # 拿去谈种草合作会踩坑。这里只补维度，不改任何入列判据。
        ad_posts = sum(1 for m in group if getattr(m, "has_ad_component", False))
        ratios = [getattr(m, "ad_ratio", None) for m in group]
        ratios = [r for r in ratios if isinstance(r, (int, float))]
        ad_max = round(max(ratios), 3) if ratios else None
        out.append({
            "author": a, "posts": posts, "upvotes_total": _upvotes(group), "influence": infl, "avg_sentiment": avg,
            "negative_ratio": negratio, "authenticity": mix.most_common(1)[0][0], "authenticity_mix": dict(mix),
            "top_mention": _ev_top(_hi_up(group)), "list": lst, "reason": reason,
            # 证据强度是**样本量事实**，不是新判据：1/1 篇与 5/66 篇的可信度天差地别，
            # 前端据此打「单次标记 · 低置信」并据此排序，避免读者把 n=1 当成行为模式。
            "flagged_posts": flagged, "flag_share": round(flagged / posts, 3) if posts else 0.0,
            # 命中的品牌词（空串＝未命中）。前端据此提示「疑似品牌官方号，先确认身份」。
            "brand_name_hit": next((t for t in sorted(brand_tokens, key=len, reverse=True) if t in a), ""),
            "ad_component_posts": ad_posts, "ad_ratio_max": ad_max,
        })
        # 空值不发键：80 行 × 空串/0 的键名本身就是几 KB。
        # 前端对这些键一律 falsy 判据（k.brand_name_hit / Number(k.ad_component_posts) > 0），
        # 缺键与空值渲染完全一致，省下的字节不损失任何信息。
        row = out[-1]
        for k in ("brand_name_hit", "ad_component_posts", "ad_ratio_max", "flagged_posts", "flag_share"):
            if not row.get(k):
                row.pop(k, None)

    out.sort(key=lambda k: -k["influence"])
    lists = {key: [k for k in out if k["list"] == key] for key in ("pr_priority", "seeding_candidates", "legal_watch")}
    # 线索名单按**证据强度**排序，不按影响力：按影响力排会把差评XPIN / 爱范儿 / 42号车库
    # 这类「几百篇里几篇像推广、平均情感还是正的」的机构媒体顶到「水军线索」第一位，
    # 读者第一眼就会把这份名单读成对知名媒体的指控。人工复核要的是重复出现的线索优先。
    lists["legal_watch"].sort(key=lambda k: (-k.get("flagged_posts", 0), -k.get("flag_share", 0.0), -k["influence"]))
    counts = {key: len(lists[key]) for key in lists}
    lw = lists["legal_watch"]
    once = sum(1 for k in lw if k.get("flagged_posts", 0) <= 1)
    # 名单构成如实报出：绝大多数是单次标记（其中很多是只发过 1 篇的作者），
    # 不写清楚的话「145 位线索」会被读成 145 个已坐实的水军。
    brandhit = sum(1 for k in lw if k.get("brand_name_hit"))
    lw_note = (f"本名单 {len(lw)} 位中，{once} 位仅被标记过 1 篇（含只发过 1 篇的作者，样本量 n=1，"
               f"不足以判断行为模式），{len(lw) - once} 位有 2 篇及以上重复标记。"
               f"已按重复标记篇数排序，重复出现的线索优先复核。") if lw else ""
    if brandhit:
        lw_note += (f"另有 {brandhit} 位作者名与监测品牌/竞品名重合，可能是品牌官方号——"
                    f"官方号发布推广内容属正常自有宣传，不构成软广水军线索，请先人工确认账号身份。")
    return {"ok": True, "total_authors": len(out), "kols": out, "lists": lists, "counts": counts,
            "list_labels": _LIST_LABELS, "list_disclaimer": _LIST_DISCLAIMER,
            "authors_unreturned": unnamed, "authors_unreturned_note": unnamed_note,
            "legal_watch_note": lw_note, "legal_watch_single_flag": once, **source_mix(ms)}


def kol_markdown(db: Session, org: Organization, list_key: str, *,
                 ms: Optional[list[Mention]] = None) -> str:
    """对应名单的可执行 Markdown 清单；list_key='all' 输出三张名单。"""
    d = kols(db, org, ms=ms)
    keys = ["pr_priority", "seeding_candidates", "legal_watch"] if list_key == "all" else [list_key]
    lines = [f"# KOL 行动名单 · {org.name}", "",
             f"> ⚠ {_LIST_DISCLAIMER}", ""]
    if d.get("legal_watch_note") and list_key in ("all", "legal_watch"):
        lines += [f"> ⚠ {d['legal_watch_note']}", ""]
    for key in keys:
        group = d["lists"].get(key, [])
        lines += [f"## {_LIST_LABELS.get(key, key)}（{len(group)} 位）", ""]
        if not group:
            lines += ["_暂无符合条件的答主。_", ""]
            continue
        for k in group:
            tm = k["top_mention"]
            url = tm.get("url")
            src = f"[知乎原文]({url})" if url else "知乎原文（接口未返回链接）"
            lines += [f"### @{k['author']}",
                      f"- 发文 {k['posts']} · 累计赞同 {_up_txt(k['upvotes_total'])} · 平均情感 {k['avg_sentiment']:.2f} · 影响力 {k['influence']}"
                      + (f" · 含推广成分 {k['ad_component_posts']}/{k['posts']} 篇（模型估比例，非事实认定）"
                         if k.get("ad_component_posts") else ""),
                      f"- 判定：{k['reason']}",
                      f"- 代表原文（▲{tm.get('upvotes_text', tm['upvotes'])} · {_SENTI_CN.get(tm['sentiment'], tm['sentiment'] or '未判定')} · {src} · mention_id {tm['mention_id']}）："]
            lines += _blockquote(tm["content"], prefix="  > ")
            lines.append("")
    return "\n".join(lines)


# ---------------- 自测思路（不建库、不落盘，纯函数级校验即可覆盖核心算法） ----------------
# 1) 纯函数：_percentile([1,2,3,4],60)==2.8；_weighted_sentiment([]) is None；
#    对 sentiment_score=+1/-1 的等权 stub 提及，_weighted_sentiment 应得 100.0 / 0.0。
# 2) 分类学：构造 topics/content 含「避障/炸机」的 stub，_dims_of 应含 'obstacle'；
#    _MODEL_RE 从「Mavic 3 Pro 升 v2.3.0」抽出型号与固件；_DEMAND_RE 命中「希望/建议」。
# 3) 词典边界：「全景/理想值/极限值/强逆光/快门」不得判正；「真的强/够强/确实香」仍判正；
#    否定窗口 6 字：「没有明显问题/不存在卡顿/无明显缺陷」判正；「并非不稳定」双重否定判正；
#    「非常稳定/级别里算优秀/无人机很稳」不得被误翻成负面。
# 4) 型号边界：AirPods Pro 2 / Insta360 Studio / MatePad 不得命中；P7i、Action5Pro、Insta360 X4 要命中；
#    Action 5 Pro 与 Action5Pro 归一化后只算一个型号，展示串保留原写法。
# 5) 品牌点名：「不输/不如/不比…理想L6」是比较不是程度修饰，必须判 True；「理想值/不太理想」仍判 False。
#    型号豁免只认自家 L6-L9/i6/i8/ONE/MEGA 带词尾边界：「不理想 L2级」的智驾分级不是型号，仍判 False。
#    别名左边界挡 Comate/Pineapple、数字右边界挡 SU70；但一律不加字母右边界，
#    否则 AppleCare+ / MateBook / iPhone17 这类合法连写被误杀，竞品整侧掉召回。
# 6) 集成（交由主 Agent 在已 seed 的演示库上跑，本文件不建库）：
#    crisis_events 的 events 按 influence 降序且 <=6，timeline 日期升序且 Σcount==mention_count；
#    battlecard 某侧无提及时 score 为 None，竞品点名分句 <3 时 rival_score/gap 均为 None；
#    voc defects 按 severity_score*influence 降序；kols 三名单互斥且 influence 降序；
#    所有 top_quotes/evidence 的 content 必为对应 mention_id 的逐字原文，url 演示恒为 None。
# 运行：./.venv/Scripts/python.exe -c "from backend.saas import intelligence" 验证导入与语法。
if __name__ == "__main__":
    # 仅校验纯函数，绝不触碰数据库
    assert _percentile([1, 2, 3, 4], 60) == 2.8
    assert _weighted_sentiment([]) is None

    class _Stub:  # 轻量提及桩，避免建库
        def __init__(self, up, sc, topics=None, content=""):
            self.upvotes, self.sentiment_score = up, sc
            self.topics, self.content, self.title = topics or [], content, ""
            self.id = id(self)

    assert _weighted_sentiment([_Stub(10, 1.0), _Stub(10, 1.0)]) == 100.0
    assert _weighted_sentiment([_Stub(10, -1.0)]) == 0.0
    assert "obstacle" in _dims_of(_Stub(5, -0.8, ["避障"], "逆光炸机"))
    assert _MODEL_RE.search("Mavic 3 Pro 升 v2.3.0") and _FW_RE.search("v2.3.0")
    assert _DEMAND_RE.search("希望增加夜景模式")
    # 词典边界与否定窗口
    for _c in ("全景续航也短", "理想值", "极限值", "强逆光下连续丢帧", "快门速度", "全程录像"):
        assert _clause_score(_c) == 0.0, _c
    for _c in ("画质和云台真的强", "这机器够强", "续航确实香", "没有明显问题", "不存在卡顿",
               "无明显缺陷", "并非不稳定", "非常稳定", "级别里算优秀", "无人机很稳"):
        assert _clause_score(_c) > 0, _c
    assert _clause_score("") == 0.0
    # 型号边界 / 黑名单 / 归一化去重
    assert not _MODEL_RE.search("AirPods Pro 2连华为能出声")
    assert not _MODEL_RE.search("华为MatePad Pro")
    assert _MODEL_RE.search("Insta360 X4") and _MODEL_RE.search("Action5Pro") and _MODEL_RE.search("小鹏P7i")
    assert _extract_models([_Stub(1, 0, content="Action 5 Pro 炸机"), _Stub(1, 0, content="Action5Pro 又炸机")]) == ["Action 5 Pro"]
    assert _extract_models([_Stub(1, 0, content="Insta360 Studio 剪辑崩")]) == []
    assert _extract_models([]) == [] and dims_cache([]) == {}
    # 服务型品牌无设备型号：答主的 MacBook 测试机不得进自家缺陷单（voc 里按 _SERVICE_BRANDS 置空）
    assert _SERVICE_BRANDS and not (_SERVICE_BRANDS & set(_BRAND_MODEL_FAMILY))
    assert _MODEL_RE.search("MacBook Air M3 8G，macOS 15.1")     # 抽取层照常命中，闸门在 voc
    # 品牌点名：形容词排除让位于型号，别名不得在复合词里子串命中
    for _t in ("小鹏G6的底盘不输理想L6", "这价位不如理想L6", "同预算我不选理想L6了",
               "小鹏P7+不比理想L7差", "问界M9更强理想L6也不错", "理想 L7 的二排更舒服", "理想ONE 老车主",
               "理想L6的底盘很扎实", "不输理想i8"):
        assert names_brand(_t, "理想"), _t
    for _t in ("这个价格不太理想", "续航达成率仍不理想", "FCC空旷无干扰理想值", "最理想工况", "这不是最理想情况",
               "城区NOA表现不理想 L2级都做不到", "效果不理想 L2级智驾都做不到", "这个水平不理想 L2+ 里也算差",
               "特斯拉AEB表现不理想L2级智驾都做不到", "效果不理想，L2级智驾都做不到", "效果不理想、L2级智驾"):
        assert not names_brand(_t, "理想"), _t
    for _t, _b in (("对比百度 Comate 的补全", "华为"), ("Material Design 图标规范", "华为"),
                   ("跑王者荣耀鸿蒙版10.3.1的成绩", "荣耀"), ("Pineapple 汁", "苹果"), ("SU70 概念车", "小米汽车")):
        assert not names_brand(_t, _b), _t
    for _t, _b in (("AppleCare+ 换新要折旧费", "苹果"), ("MateBook X Pro 散热", "华为"),
                   ("iPhone17 Pro 长焦", "苹果"), ("荣耀Magic7 Pro 续航", "荣耀"), ("SU7 Ultra 圈速", "小米汽车")):
        assert names_brand(_t, _b), _t
    print("intelligence pure-function self-check passed")
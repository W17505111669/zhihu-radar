"""离线演示智库装载器：9 大产业实战空间 · 2790 条知乎结构讨论（1055 条 ≥500 字）· 100 大知乎热门话题。

V11 结构升级（语料已按此口径全量重写）：每条 entry 承载真实知乎结构，
全部新字段**可选**，缺失时落库为空列表/空字典/0，前端优雅降级，老数据不崩：
- `tier`：head/waist/tail 长文分层；缺省按字数推断（≥1200 head，≥500 waist，其余 tail）；
- `content`：允许多段（空行分段），长文可含「【实测条件】」这类独占一行的小标题；
- `comments`：评论楼 [{author, content, upvotes, kind}]，
  kind ∈ support/oppose/question/joke/official/folded；
- `author_meta`：答主画像 {followers, verified, domain, answers}；
- `question`：问题层级 {title, followers, views}；
- `collections` / `comment_count`：收藏数 / 评论总数。

**当前真实状态（V11 已装配）**：2790 条，均长 501.0 字，跨度 141–1989 字；
head 420 / waist 986 / tail 1384；评论楼 8598 条、答主画像 1850 条、问题层级 1850 条；
≥500 字 1055 条、≥1000 字 420 条；正文去重率 100%、前 25 字去重率 100%。
产业覆盖：大疆 / 小鹏 / 华为 / 影石 / 小米 / 米哈游 / 霸王茶姬 / 飞书 + 热榜广场。

合规红线（务必遵守）：
- 本智库全部为**原创虚构演示内容**，不是真实知乎抓取数据；每条 `url` 一律留空（None），
  绝不伪造 zhihu.com 链接；组织名与前端均明确标注「演示」。
- 真实知乎数据只能通过 `backend/zhihu_api.py` 官方开放接口获取
  （见 `services.deep_harvest_monitor` 与 `scripts/sync_zhihu_corpus.py`）。

质检双层，全部程序化硬校验，不靠人工目测：
- `assert_quality()`：总量 ≥1800、每空间 ≥280、正文均长 ≥180 字、正文 100% 去重、
  任意两条前 25 字不重复、热榜话题 100 个覆盖 7 大领域；
- `assert_depth()`：head 层 ≥1200 字且 ≥3 段、head 必带评论楼与答主画像、
  全库 ≥500 字条目 ≥600、评论总数 ≥3000。
两者由 `scripts/assemble_corpus_v11.py` 装配时与 `tests/test_saas.py` 回归时同时执行；
`assert_quality` 保持宽松口径以兼容 V10 历史脚本，深度门槛由 `assert_depth` 独立把守。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
from functools import lru_cache
from pathlib import Path

from sqlalchemy import select, func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .models import Organization, Monitor, Mention, Alert, Report, HotTopic

_log = logging.getLogger(__name__)

CORPUS_PATH = Path(__file__).with_name("seed_corpus.json")

DEMO_NOTICE = ("离线演示智库 · 原创虚构内容，非真实知乎抓取；条目 url 一律留空。"
               "真实数据请配置 ZHIHU_ACCESS_SECRET 走官方开放接口。")

# 实拉 hot_list（未随包 real_hot.json）时的热榜来源声明兜底。
# 与 real_corpus.NOTICE 严格区分：那是 zhihu_search 品牌长文的声明，接口名不能混用。
HOT_REAL_NOTICE = ("真实热榜：话题来自知乎开放平台 hot_list 官方接口，观点来自 question_answers 官方接口，"
                   "链接均为真实知乎地址。接口未返回热度、极化度，也未返回回答作者、赞同数、评论数 —— "
                   "这些字段一律留空并标注「未返回」，不代表 0。观点正文是接口提供的摘要（非全文）。")

# 9 大产业实战空间（顺序即前端下拉顺序，默认第一个）
SPACES = [
    {"key": "dji", "name": "大疆创新 · 消费无人机与影像", "short": "大疆创新", "icon": "🚁",
     "brand": "大疆", "monitor": "大疆无人机口碑", "keywords": ["大疆 炸机", "大疆 避障", "Mavic 3 Pro", "Mini 4 Pro"],
     "competitors": ["影石", "安克"]},
    {"key": "xpeng", "name": "小鹏汽车 · 城市智驾与新能源", "short": "小鹏汽车", "icon": "🚗",
     "brand": "小鹏", "monitor": "小鹏智驾与交付口碑", "keywords": ["XNGP", "MONA M03", "小鹏 P7+", "小鹏 交付"],
     "competitors": ["理想", "问界", "小米汽车"]},
    {"key": "huawei", "name": "华为鸿蒙 · 终端与智驾生态", "short": "华为鸿蒙", "icon": "📱",
     "brand": "华为", "monitor": "鸿蒙生态与终端口碑", "keywords": ["HarmonyOS NEXT", "乾崑智驾 ADS", "华为 Mate", "鸿蒙 适配"],
     "competitors": ["苹果", "小米"]},
    {"key": "insta360", "name": "影石 · 全景影像出海", "short": "影石 Insta360", "icon": "🎥",
     "brand": "影石", "monitor": "影石全景影像与出海口碑", "keywords": ["Insta360 X4", "Ace Pro 2", "影石 全景", "影石 出海"],
     "competitors": ["大疆", "GoPro"]},
    {"key": "xiaomi", "name": "小米汽车 SU7 · 交付与操控", "short": "小米汽车", "icon": "⚡",
     "brand": "小米汽车", "monitor": "小米 SU7 交付与产品口碑", "keywords": ["小米 SU7", "SU7 Ultra", "小米汽车 交付", "小米 智驾"],
     "competitors": ["特斯拉", "极氪"]},
    {"key": "mihoyo", "name": "米哈游 · 开放世界与二游运营", "short": "米哈游", "icon": "🎮",
     "brand": "米哈游", "monitor": "米哈游版本运营与口碑",
     "keywords": ["原神 版本", "崩坏星穹铁道", "绝区零", "米哈游 抽卡"], "competitors": ["腾讯", "网易"]},
    {"key": "chagee", "name": "霸王茶姬 · 新茶饮连锁与出海", "short": "霸王茶姬", "icon": "🧋",
     "brand": "霸王茶姬", "monitor": "霸王茶姬门店与产品口碑",
     "keywords": ["霸王茶姬 热量", "霸王茶姬 加盟", "伯牙绝弦", "霸王茶姬 食安"],
     "competitors": ["蜜雪冰城", "喜茶", "古茗"]},
    {"key": "feishu", "name": "飞书 · 企业协同与组织管理", "short": "飞书", "icon": "🗂",
     "brand": "飞书", "monitor": "飞书产品与组织管理口碑",
     "keywords": ["飞书 OKR", "飞书 多维表格", "飞书 私有化", "飞书 绩效"],
     "competitors": ["钉钉", "企业微信", "Slack"]},
    {"key": "hot_plaza", "name": "知乎全网热门话题广场", "short": "热榜广场", "icon": "🔥",
     "brand": "全网热榜", "monitor": "知乎热榜破圈雷达", "keywords": [], "competitors": []},
]
SPACE_BY_KEY = {s["key"]: s for s in SPACES}
HOT_CATEGORIES = ["AI大模型", "新能源智驾", "消费电子出海", "半导体硬科技", "大湾区双城", "财经商业", "职场与社会"]


@lru_cache(maxsize=1)
def load_corpus() -> dict:
    with CORPUS_PATH.open(encoding="utf-8") as f:
        return json.load(f)


def space_entries(key: str) -> list[dict]:
    c = load_corpus()
    if key == "hot_plaza":
        return [o for t in c.get("hot_topics", []) for o in t.get("opinions", [])]
    return list(c.get("spaces", {}).get(key, {}).get("entries", []))


def hot_topics() -> list[dict]:
    return list(load_corpus().get("hot_topics", []))


def all_entries() -> list[dict]:
    return [e for s in SPACES for e in space_entries(s["key"])]


# ---------------- V24 演示入口改吐真实语料（source-aware 落库路径） ----------------
# 设计要点：**虚构档案与它的质检闸门完全不动**。
# load_corpus / space_entries / all_entries / quality_report / assert_quality / assert_depth
# 继续读取并校验 seed_corpus.json —— 「url 必空 / corpus- 前缀 / tier 字数区间 / evt_ 前缀 /
# author_meta / question」这些是**虚构语料的构造保证**，对虚构档案永远成立。
# 换源的只有**落库路径**：seed_space / seed_hot_topics 改走下面的 serve_* 系列。
# 两者刻意分开，否则真实语料会去撞虚构语料的构造保证，闸门只能靠放宽来「修」——那是自欺。
REAL_HOT_PATH = Path(__file__).with_name("real_hot.json")


@lru_cache(maxsize=1)
def load_real_hot() -> dict:
    """随包真实热榜（hot_list 话题 + question_answers 真实回答）。缺失/损坏 → 空 dict，回退虚构。"""
    if not REAL_HOT_PATH.exists():
        return {}
    try:
        return json.loads(REAL_HOT_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _log.warning("随包真实热榜 %s 读取失败，本次回退虚构话题", REAL_HOT_PATH.name)
        return {}


def real_serving() -> bool:
    """落库路径当前是否吐真实语料（任一空间有真实条目即为真）。"""
    from . import real_corpus as RC          # 局部 import：real_corpus 反向依赖本模块的 SPACE_BY_KEY
    return RC.available() or bool(load_real_hot().get("topics"))


def serve_entries(key: str) -> list[dict]:
    """**落库**用的条目：真实语料优先，该空间没有真实条目才回退虚构档案。

    回退是**逐空间**的，且虚构行继续走 corpus- 前缀 + url 留空 —— 两类前缀绝不混用。
    来源声明一律按**实际落库行数**算（见 serve_notice），不按入口猜。
    """
    from . import real_corpus as RC
    if key == "hot_plaza":
        real = [o for t in load_real_hot().get("topics", []) for o in (t.get("opinions") or [])]
    elif RC.available():
        real = list(RC.doc().get("spaces", {}).get(key, {}).get("entries", []))
    else:
        real = []
    return real or space_entries(key)


def serve_hot_topics() -> list[dict]:
    """落库用的热榜话题：真实 hot_list 优先，缺失才回退虚构 100 条。"""
    ts = load_real_hot().get("topics") or []
    return list(ts) if ts else hot_topics()


def serve_notice(demo_n: int) -> str:
    """**仅品牌空间**（zhihu_search 全文）的来源声明。

    ⚠ 不要拿它当通用声明：热榜走 hot_list + question_answers，套这句会印出错误的接口名。
    热榜用 serve_hot_notice()，跨空间的提及明细用 mentions_notice()，
    单空间用 space_notice()，随包整体用 corpus_notice()。
    """
    from . import real_corpus as RC
    return DEMO_NOTICE if demo_n else RC.NOTICE


def hot_real_notice() -> str:
    """热榜的真实来源声明。

    热榜话题走 hot_list、观点走 question_answers，**都不是 zhihu_search**。
    随包快照自带 notice 就用它；实拉刷新（库里有真实话题但没随包文件）退到本常量，
    绝不退到 real_corpus.NOTICE —— 那会把品牌语料的接口名印到热榜页上。
    """
    return load_real_hot().get("notice") or HOT_REAL_NOTICE


def _join_notices(parts: list[str]) -> str:
    seen, out = set(), []
    for p in parts:
        if p and p not in seen:
            seen.add(p); out.append(p)
    return " ".join(out)


def serve_hot_notice(demo_n: int, real_n: int = 0) -> str:
    """GET/POST /hot-topics 专用声明。混合库（既有虚构又有真实）两条都要说。"""
    parts = []
    if demo_n:
        parts.append(DEMO_NOTICE)
    if real_n or not demo_n:
        parts.append(hot_real_notice())
    return _join_notices(parts)


def mentions_notice(demo_n: int, brand_real_n: int, hot_real_n: int) -> str:
    """GET /mentions 跨空间，来源必须按**库里实际有什么**聚合。

    提及明细同时含品牌长文（zhihu_search 全文）与热榜观点（question_answers 摘要）。
    只吐 real_corpus.NOTICE 等于对热榜那 150 条作错误的接口来源声明。
    """
    from . import real_corpus as RC
    parts = []
    if demo_n:
        parts.append(DEMO_NOTICE)
    if brand_real_n:
        parts.append(RC.NOTICE)
    if hot_real_n:
        parts.append(hot_real_notice())
    return _join_notices(parts)


def space_notice(key: str, demo_n: int) -> str:
    """按**该空间实际来源**给声明。

    品牌空间来自 zhihu_search（全文）；热榜广场的话题来自 hot_list、观点来自 question_answers
    且正文只是摘要。一律套 real_corpus.NOTICE 会给热榜广场挂错误的接口来源声明。
    """
    from . import real_corpus as RC
    if demo_n:
        return DEMO_NOTICE
    if key == "hot_plaza":
        return hot_real_notice()
    return RC.NOTICE


def corpus_notice() -> str:
    """随包语料的来源声明：按**各空间实际来源**聚合，不用单一全局布尔。

    回退是逐空间的（real_corpus.json 在、real_hot.json 不在时热榜仍走虚构），
    全局 OR 会在这种情况下宣称「全部真实」——那正是漏打包时最需要对评委说清楚的一句。
    """
    from . import real_corpus as RC
    parts = []
    keys = [s["key"] for s in SPACES]
    if any(serve_is_demo(k) for k in keys):
        parts.append(DEMO_NOTICE)
    if any(not serve_is_demo(k) for k in keys if k != "hot_plaza"):
        parts.append(RC.NOTICE)
    if not serve_is_demo("hot_plaza"):
        parts.append(hot_real_notice())
    return _join_notices(parts)


def serve_is_demo(key: str) -> bool:
    """该空间落库的行是否虚构。真实条目恒带接口 external_id，虚构条目恒不带 —— 与 _mention 分支同源。

    存在的理由：跨空间总榜原来写 `any_demo = any_demo or space is not None`，
    把「是沙盒空间」直接当成「内容是虚构」。换源后那是假话：9 个沙盒组织装的全是真实语料。
    """
    es = serve_entries(key)
    return bool(es) and all(not e.get("external_id") for e in es)


def _real_published(e: dict):
    """真实发布时间：直接读语料值，**绝不用 now- 偏移合成**（那会把十年真实分布压成 24 小时）。"""
    v = e.get("published_at")
    if not v:
        return None
    try:
        return dt.datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return None


# ---------------- V11 分层与段落（缺省推断口径，assert_depth 与本节同源） ----------------
TIER_HEAD_CHARS = 1200   # head 层字数下限（与 assert_depth 的 V11 目标一致）
TIER_WAIST_CHARS = 500   # waist 层字数下限；不足则 tail


def _paragraphs(content: str) -> list[str]:
    """正文段落：按空行分段，忽略空段。老数据单段落 → 恒为 1 段。"""
    return [p for p in (content or "").split("\n\n") if p.strip()]


def _tier(e: dict) -> str:
    """长文分层：显式 tier 优先；缺失/非法值按字数推断（语料重写前的过渡口径）。"""
    t = e.get("tier")
    if t in ("head", "waist", "tail"):
        return t
    n = len(e.get("content", ""))
    return "head" if n >= TIER_HEAD_CHARS else ("waist" if n >= TIER_WAIST_CHARS else "tail")


# ---------------- 程序化质检（A4 验收同源） ----------------
def quality_report() -> dict:
    c = load_corpus()
    per_space, entries = {}, []
    for s in SPACES:
        es = space_entries(s["key"])
        per_space[s["key"]] = {"name": s["name"], "count": len(es),
                               "avg_chars": round(sum(len(e["content"]) for e in es) / len(es), 1) if es else 0,
                               "authors": len({e["author"] for e in es}),
                               "events": len({e["event_key"] for e in es})}
        entries += es
    contents = [e["content"] for e in entries]
    heads = [re.sub(r"\s+", "", x)[:25] for x in contents]
    lengths = [len(x) for x in contents]
    topics = c.get("hot_topics", [])
    cats = {t.get("category") for t in topics}
    # V11 深度统计：本节只统计，硬门槛在独立的 assert_depth（装配与 pytest 会同时跑）
    tiers = {"head": 0, "waist": 0, "tail": 0}
    paras: dict[int, int] = {}
    with_comments = total_comments = with_meta = with_question = 0
    for e in entries:
        tiers[_tier(e)] += 1
        k = len(_paragraphs(e["content"]))
        paras[k] = paras.get(k, 0) + 1
        cs = e.get("comments") or []
        with_comments += 1 if cs else 0
        total_comments += len(cs)
        with_meta += 1 if e.get("author_meta") else 0
        with_question += 1 if e.get("question") else 0
    return {
        "total": len(entries),
        "per_space": per_space,
        "avg_chars": round(sum(lengths) / len(lengths), 1) if lengths else 0,
        "min_chars": min(lengths) if lengths else 0,
        "max_chars": max(lengths) if lengths else 0,
        "unique_contents": len(set(contents)),
        "duplicate_contents": len(contents) - len(set(contents)),
        "unique_head25": len(set(heads)),
        "duplicate_head25": len(heads) - len(set(heads)),
        "hot_topic_count": len(topics),
        "hot_categories": sorted(cats),
        "hot_opinions": sum(len(t.get("opinions", [])) for t in topics),
        "authors": len({e["author"] for e in entries}),
        "events": len({e["event_key"] for e in entries}),
        # ---- V11 深度统计（缺失字段按空值计，老数据全 0 属预期） ----
        "tier_distribution": tiers,
        "paragraph_distribution": {str(k): paras[k] for k in sorted(paras)},
        "entries_with_comments": with_comments,
        "total_comments": total_comments,
        "entries_with_author_meta": with_meta,
        "entries_with_question": with_question,
        "entries_ge_500": sum(1 for n in lengths if n >= 500),
        "entries_ge_1000": sum(1 for n in lengths if n >= 1000),
    }


def assert_quality(min_total: int = 1800, min_per_space: int = 280, min_avg: int = 180,
                   min_topics: int = 100) -> dict:
    """硬校验，任何一项不达标立即抛错——防止模板注水悄悄混进提交包。

    本函数守「规模 / 去重 / 热榜覆盖」这层通用底线，口径保持宽松以兼容 V10 历史脚本；
    V11 分层长文深度由独立的 assert_depth() 把关，装配与 pytest 会同时跑两者。"""
    q = quality_report()
    errs = []
    if q["total"] < min_total:
        errs.append(f"总条数 {q['total']} < {min_total}")
    for k, v in q["per_space"].items():
        if v["count"] < min_per_space:
            errs.append(f"空间 {k} 仅 {v['count']} 条 < {min_per_space}")
    if q["avg_chars"] < min_avg:
        errs.append(f"正文均长 {q['avg_chars']} < {min_avg}")
    if q["duplicate_contents"]:
        errs.append(f"正文重复 {q['duplicate_contents']} 条（要求去重率 100%）")
    if q["duplicate_head25"]:
        errs.append(f"前 25 字重复 {q['duplicate_head25']} 条（要求任意两条前 25 字不得重复）")
    if q["hot_topic_count"] < min_topics:
        errs.append(f"热榜话题 {q['hot_topic_count']} < {min_topics}")
    missing = [c for c in HOT_CATEGORIES if c not in q["hot_categories"]]
    if missing:
        errs.append(f"热榜缺领域 {missing}")
    if errs:
        raise AssertionError("演示智库质检未通过：" + "；".join(errs))
    return q


def assert_depth(min_head_chars: int = TIER_HEAD_CHARS, min_head_paragraphs: int = 3,
                 min_entries_ge500: int = 600, min_total_comments: int = 3000,
                 raise_on_fail: bool = True) -> dict:
    """V11 深度硬校验（独立函数，与 assert_quality 并列执行，不内嵌其中）。

    目标：head 层 ≥1200 字且 ≥3 段、head 条目必须带 comments 与 author_meta、
    全库 ≥500 字条目 ≥600、评论总数 ≥3000。V11 语料实测全部达标
    （head 420 条、≥500 字 1055 条、评论 8598 条）。
    未达标时汇总**全部**差距（含每类前 5 个示例条目）后抛 AssertionError；
    raise_on_fail=False 则不抛错只返回报告，便于重写期间逐项核对进度。
    """
    q = quality_report()
    heads = [(f"{s['key']}#{i}", e)
             for s in SPACES for i, e in enumerate(space_entries(s["key"]))
             if _tier(e) == "head"]
    failures: list[str] = []

    def _flag(label: str, bad: list, fmt) -> None:
        if bad:
            examples = "、".join(fmt(t, e) for t, e in bad[:5])
            failures.append(f"{label}：{len(bad)}/{len(heads)} 条（例：{examples}）")

    if not heads:
        failures.append("head 层条目为 0（V11 要求分层长文，当前无任何 head 层条目）")
    _flag(f"head 层正文不足 {min_head_chars} 字",
          [(t, e) for t, e in heads if len(e.get("content", "")) < min_head_chars],
          lambda t, e: f"{t} 仅 {len(e['content'])} 字")
    _flag(f"head 层正文不足 {min_head_paragraphs} 段",
          [(t, e) for t, e in heads if len(_paragraphs(e.get("content", ""))) < min_head_paragraphs],
          lambda t, e: f"{t} 仅 {len(_paragraphs(e['content']))} 段")
    _flag("head 层缺 comments 评论楼",
          [(t, e) for t, e in heads if not e.get("comments")], lambda t, e: t)
    _flag("head 层缺 author_meta 答主画像",
          [(t, e) for t, e in heads if not e.get("author_meta")], lambda t, e: t)
    if q["entries_ge_500"] < min_entries_ge500:
        failures.append(f"全库 ≥500 字条目 {q['entries_ge_500']} < {min_entries_ge500}")
    if q["total_comments"] < min_total_comments:
        failures.append(f"评论总数 {q['total_comments']} < {min_total_comments}")
    report = {"passed": not failures, "failures": failures,
              "head_entries": len(heads),
              "tier_distribution": q["tier_distribution"],
              "entries_ge_500": q["entries_ge_500"],
              "entries_ge_1000": q["entries_ge_1000"],
              "entries_with_comments": q["entries_with_comments"],
              "total_comments": q["total_comments"],
              "entries_with_author_meta": q["entries_with_author_meta"],
              "entries_with_question": q["entries_with_question"]}
    if failures and raise_on_fail:
        raise AssertionError("V11 深度质检未通过：" + "；".join(failures))
    return report


# ---------------- 落库 ----------------
def _real_mention(org_id: int, monitor_id: int, space: dict, e: dict, eid: str, now) -> Mention:
    """真实支：external_id 是接口 ContentID / ContentToken，url 是真实知乎地址。

    字段口径与 real_corpus.seed_real 严格一致 —— 同一份语料两个入口落库结果必须逐字段相同，
    否则「真实语料入口」与「演示入口」会给出两套数字。接口未返回的字段一律 None，绝不补 0。
    """
    return Mention(
        org_id=org_id, monitor_id=monitor_id, external_id=eid,
        title=(e.get("title") or "")[:400], content=e.get("content") or "",
        author=e.get("author"), upvotes=e.get("upvotes"),
        url=e.get("url") or None,                      # 真实知乎链接，绝不伪造
        published_at=_real_published(e), created_at=now,
        sentiment=e.get("sentiment", "neutral"),
        sentiment_score=float(e.get("sentiment_score") or 0),
        risk_level=e.get("risk_level", "low"), risk_reason=mark_truncated(e.get("risk_reason") or ""),
        topics=e.get("topics") or [], is_competitor=bool(e.get("is_competitor")),
        matched_brand=e.get("matched_brand") or space["brand"],
        authenticity=e.get("authenticity", "real_user"),
        event_key=(e.get("event_key") or "")[:64], analyzed=bool(e.get("analyzed", True)),
        comments=e.get("comments") or [], comment_count=e.get("comment_count"),
        content_type=e.get("content_type"), authority_level=e.get("authority_level"),
        author_badge_text=e.get("author_badge_text"), ranking_score=e.get("ranking_score"),
        is_org_account=bool(e.get("is_org_account")), is_summary=bool(e.get("is_summary")),
        quality_pass=bool(e.get("quality_pass")),
        content_chars=e.get("content_chars") or len(e.get("content") or ""),
        # V20 真实性判定依据：比例 + 原文逐字证据必须落库，否则评委无法自己复核。
        # 旧条目没有这些字段时留 NULL/空，**绝不补 0 冒充「已按新口径判过」**。
        ad_ratio=e.get("ad_ratio"), ad_evidence=e.get("ad_evidence") or [],
        has_ad_component=bool(e.get("has_ad_component")),
        authenticity_reason=e.get("authenticity_reason") or None,
    )


def _mention(org_id: int, monitor_id: int, space: dict, e: dict, idx: int, now) -> Mention:
    """条目 → Mention。**两支严格分开，前缀不可混用**：

    - 带 external_id（接口 ContentID / ContentToken）→ 真实支，见 _real_mention；
    - 不带 → 虚构支，corpus-{空间}-{序号} + url 留空 + day_offset 合成时间（口径逐字保留）。

    quality.is_demo_row 只看前缀，所以真实行绝不能落 corpus-/demo- 前缀，
    否则 2959 条真实内容会被盖「原创虚构」灰标、真实原文链接整块消失。
    """
    eid = str(e.get("external_id") or "")
    if eid:
        return _real_mention(org_id, monitor_id, space, e, eid, now)
    off = int(e.get("day_offset", 0))
    ts = now - dt.timedelta(days=off, minutes=(idx * 37) % 1440)
    return Mention(
        org_id=org_id, monitor_id=monitor_id,
        external_id=f"corpus-{space['key']}-{idx}",        # 演示条目：无真实外部 ID
        title=e["title"][:400], content=e["content"], author=e["author"],
        upvotes=int(e["upvotes"]), url=None,               # 合规：演示 url 一律留空
        published_at=ts, created_at=ts,
        sentiment=e["sentiment"], sentiment_score=float(e["sentiment_score"]),
        risk_level=e["risk_level"], risk_reason=mark_truncated(e.get("risk_reason", "")),
        topics=e.get("topics", []), is_competitor=bool(e.get("is_competitor", False)),
        matched_brand=space["brand"], authenticity=e.get("authenticity", "real_user"),
        event_key=e.get("event_key", "")[:64], analyzed=True,
        # V11 结构化长文 5 字段：全部可选，缺失/None 落空值（老语料无新字段，不得 KeyError）
        comments=e.get("comments") or [],
        author_meta=e.get("author_meta") or {},
        question=e.get("question") or {},
        collections=int(e.get("collections") or 0),
        comment_count=int(e.get("comment_count") or 0),
        # V13：演示语料也按**同一把质量尺**打标，否则「只看高质量」在演示沙盒里恒为空。
        # 这些是从演示正文本身算出来的（字数/互动），不是伪造接口字段；
        # content_type / authority_level / ranking_score 保持 None —— 演示数据没有接口来源，
        # 不能假称这些是知乎返回的。is_summary=False：演示条目就是完整正文。
        content_chars=len(e["content"]),
        quality_pass=_demo_quality(e),
        is_summary=False,
    )


def _demo_quality(e: dict) -> bool:
    """演示条目的质量判定：与真实采集共用 quality.quality（≥500 字且有互动，或急性事件）。"""
    from . import quality as _q
    return _q.quality({"ContentText": e.get("content") or "",
                       "VoteUpCount": int(e.get("upvotes") or 0),
                       "CommentCount": int(e.get("comment_count") or 0)})["pass"]


def seed_space(db: Session, org: Organization, space: dict, now=None) -> dict:
    """把某个产业空间的演示智库灌入该组织：监控 + 提及 + 风险告警 + 逐字接地简报。
    只在调用方事务内 add，不自行 commit —— 九空间一次性 add_all 单事务提交，保证秒级初始化。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    mon = Monitor(org_id=org.id, name=space["monitor"], brand=space["brand"],
                  keywords=space["keywords"], competitors=space["competitors"],
                  # 与 real_corpus.py 同一口径：随包语料是**历史快照**，不是 ongoing 监控。
                  # 漏置这一行会让前端把快照渲染成绿色「调度中·每 60 分钟自动运行」，
                  # 同格却又写「从未运行」——评委读到的是「正在被监控」，与快照语义相反。
                  is_active=False)
    db.add(mon); db.flush()
    entries = serve_entries(space["key"])
    ms = [_mention(org.id, mon.id, space, e, i, now) for i, e in enumerate(entries)]
    db.add_all(ms); db.flush()
    # 来源按**实际落库行**判，不按入口猜：逐空间回退时同一组织可能混有两类行。
    from . import quality as Q
    demo_n = sum(1 for m in ms if Q.is_demo_row(m))
    real_n = len(ms) - demo_n
    src = "演示" if demo_n else "真实语料"
    alerts = [Alert(org_id=org.id, mention_id=m.id, kind="risk", severity=m.risk_level,
                    message=f"[{m.risk_level}] {space['brand']}: {m.risk_reason or m.title[:60]}")
              for m in ms if m.risk_level in ("high", "critical") and not m.is_competitor]
    db.add_all(alerts)
    # V25n 口径修正：声量爆发原来把**竞品**负面算进品牌自己的条数。
    # 同一张卡上「风险预警」显式排除竞品（上一行 not m.is_competitor），
    # 「声量爆发」却全量计入，两行共用同一个品牌名前缀 → 把竞品事故记到自家账上。
    # 修法不是删数字：本品牌口径收敛，竞品条数单列标注，总量守恒且口径写在屏幕上。
    neg_all = [m for m in ms if m.sentiment == "negative"]
    comp_neg = [m for m in neg_all if m.is_competitor]
    top = sorted([m for m in neg_all if not m.is_competitor], key=lambda m: -(m.upvotes or 0))
    comp_txt = f"；另有 {len(comp_neg)} 条竞品负面，未计入本品牌口径" if comp_neg else ""
    # 热榜广场是跨品牌话题空间，语料没有品牌归属字段，冠以「全网热榜：N 条负面」
    # 会被读成某个品牌的口碑事故。主语改成空间合计并写明归属缺失。
    plaza = space["key"] == "hot_plaza"
    subject = (f"{space['short']}（跨品牌话题合计 · 接口未返回品牌归属，无法区分本品/竞品）"
               if plaza else space["brand"])
    if top:
        up_txt = top[0].upvotes if top[0].upvotes is not None else "未返回"
        ek = top[0].event_key
        if ek:
            cnt = sum(1 for m in top if m.event_key == ek)
            msg = (f"[声量爆发·{src}] {subject}：{ek} 事件 {cnt} 条高赞负面集中发酵，"
                   f"最高赞同 {up_txt}{comp_txt}")
        else:
            # 真实语料 event_key 全空（接口不提供事件标识）：**绝不能把「全部负面」说成一个事件**。
            # 旧口径 ev = event_key or "集中负面" 会把 N 条无关负面谎报成单一事件集中发酵。
            msg = (f"[声量爆发·{src}] {subject}：{len(top)} 条负面中最高赞同 {up_txt}"
                   f"（接口未提供事件标识，本条未做事件聚类）{comp_txt}")
        db.add(Alert(org_id=org.id, mention_id=top[0].id, kind="spike", severity="high", message=msg))
    elif comp_neg:
        # 本品牌 0 条负面、竞品有负面：整条告警不能静默消失（缺失≠0，也不等于没有）。
        db.add(Alert(org_id=org.id, mention_id=comp_neg[0].id, kind="spike", severity="high",
                     message=(f"[声量爆发·{src}] {subject}：本品牌 0 条负面；"
                              f"{len(comp_neg)} 条负面全部来自竞品，未计入本品牌口径"
                              f"（接口未提供事件标识，本条未做事件聚类）")))
    brief = corpus_report_brief(ms, space, src=("演示智库" if demo_n else "真实语料"), demo=bool(demo_n))
    notice = space_notice(space["key"], demo_n)
    brief["notice"] = notice
    # 报告周期：真实语料是十年历史快照，写 now 的「2026-12」会被读成「这一个月 375 条」。
    # 用入库行 published_at 的实际跨度；虚构分支本就是 now-day_offset 合成的近月数据，保持原口径。
    pubs = [m.published_at for m in ms if m.published_at]
    if demo_n:
        period = now.strftime("%Y-%m")
    elif not pubs:
        # question_answers 不返回发布时间：绝不能拿装载月份冒充「这一个月的舆情」。
        period = "发布时间未返回"
    else:
        lo, hi = min(pubs), max(pubs)
        period = (lo.strftime("%Y-%m") if lo.strftime("%Y-%m") == hi.strftime("%Y-%m")
                  else f"{lo.strftime('%Y-%m')} ~ {hi.strftime('%Y-%m')} · 历史快照")
    rep = Report(org_id=org.id, monitor_id=mon.id, title=f"{space['name']} · 舆情决策简报（{src}）",
                 period=period,
                 summary={**corpus_summary(ms, mon.id), "demo": bool(demo_n),
                          "demo_count": demo_n, "real_count": real_n,
                          "notice": notice, "brief_source": "template", "brief": brief})
    db.add(rep)
    return {"monitor_id": mon.id, "mentions": len(ms), "alerts": len(alerts), "report_id": rep.id}


def corpus_summary(ms: list, monitor_id: int) -> dict:
    """与 services.generate_report 的 summary **字段完全一致**，
    这样决策简报页 / Markdown 导出 / HTML 战报对演示简报与真实简报一视同仁。"""
    from .services import influence_weight
    n = len(ms)
    senti = {"positive": 0, "negative": 0, "neutral": 0}
    risk = {"low": 0, "medium": 0, "high": 0, "critical": 0}
    auth = {"real_user": 0, "suspected_ad": 0, "suspected_troll": 0, "sarcasm": 0}
    topics, comp = {}, 0
    w_total = w_neg = 0.0
    for m in ms:
        senti[m.sentiment] = senti.get(m.sentiment, 0) + 1
        risk[m.risk_level] = risk.get(m.risk_level, 0) + 1
        auth[m.authenticity] = auth.get(m.authenticity, 0) + 1
        comp += 1 if m.is_competitor else 0
        w = influence_weight(m.upvotes); w_total += w
        if m.sentiment == "negative":
            w_neg += w
        for t in (m.topics or []):
            topics[t] = topics.get(t, 0) + 1
    top = sorted(topics.items(), key=lambda x: -x[1])[:8]
    return {"monitor_id": monitor_id, "total": n, "sentiment": senti, "risk": risk,
            "competitor_mentions": comp, "authenticity": auth,
            "negative_ratio": round(senti["negative"] / n, 3) if n else 0,
            "weighted_negative_ratio": round(w_neg / w_total, 3) if w_total else 0,
            "top_topics": [{"name": t, "count": c} for t, c in top],
            "high_risk": [{"title": m.title, "url": m.url, "reason": m.risk_reason}
                          for m in ms if m.risk_level in ("high", "critical")][:10]}


def seed_hot_topics(db: Session, org: Organization, topics: list[dict] = None) -> int:
    """话题落库。**按有无真实链接分流**：虚构话题 url 恒空（严禁伪造 zhihu 链接），真实话题带官方地址。

    真实 hot_list **不返回**热度/极化度/分类/关联品牌（实测 field_inventory 只有
    Title/Url/ThumbnailUrl/Summary）—— 一律落 NULL/空，前端印「未返回」，**绝不补 0**。
    从前真实路径写 heat=0 / polarization=0.0，界面显示「热度 0 / 极化 0%」，
    等于把「接口没说」冒充成「真的为零」，已随本次换源一并修掉。
    """
    topics = topics if topics is not None else serve_hot_topics()
    rows = []
    for t in topics:
        url = (t.get("url") or "").strip() or None
        rows.append(HotTopic(
            org_id=org.id, title=t["title"][:400], category=t.get("category") or "",
            heat=(int(t["heat"]) if t.get("heat") is not None else None),
            polarization=(float(t["polarization"]) if t.get("polarization") is not None else None),
            summary=t.get("summary", ""), url=url,
            related_brands=t.get("related_brands") or [], opinions=t.get("opinions") or [],
            is_demo=url is None))
    db.add_all(rows)
    return len(rows)


def corpus_report_brief(ms: list, space: dict, *, src: str = "演示智库", demo: bool = True) -> dict:
    """从真实入库统计推导的**模板草稿**简报：根因逐字取自智库原文 → 原文接地率 100%，不调用大模型。

    src / demo 必须由调用方按**实际落库来源**传入：写死「[演示智库]」会让全真实语料的简报
    标题写「真实语料」、正文首句却写「[演示智库]」，同一张卡自相矛盾，还会进 HTML 战报与导出。
    """
    from .services import influence_weight, HIDDEN_CRISIS_GAP
    from .intelligence import _clip_label
    n = len(ms)
    negs = [m for m in ms if m.sentiment == "negative"]
    w_total = sum(influence_weight(m.upvotes) for m in ms) or 1.0
    w_neg = sum(influence_weight(m.upvotes) for m in negs)
    plain = round(len(negs) / n * 100, 1) if n else 0
    weighted = round(w_neg / w_total * 100, 1)
    top_neg = sorted(negs, key=lambda m: -(m.upvotes or 0))
    events = {}
    for m in negs:
        if m.event_key:
            events.setdefault(m.event_key, []).append(m)
    hot_events = sorted(events.items(), key=lambda kv: -sum(influence_weight(x.upvotes) for x in kv[1]))[:3]
    ev_txt = "、".join(f"{k}（{len(v)} 条）" for k, v in hot_events)

    # V25n：占位串不能当事件名嵌进句子。真实语料 event_key 恒空，
    # 原来会印出「负面主要集中在 无集中事件。」——把「没有」说成一个叫「无集中事件」的事件。
    if hot_events:
        ev_sent = f"负面主要集中在 {ev_txt}。"
    elif negs:
        ev_sent = "负面提及未携带事件标注，未聚类出集中事件。"
    else:
        ev_sent = "本批语料未检出负面提及。"

    # V25n：加权/声量差按全站唯一的 10pp 判据三分支如实报告。
    # 原来 >0pp 就定性「高赞大 V 主导的隐性危机」，+0.6pp 的进位噪声也照样定性，
    # 与副驾驶同一个量的 10pp 口径当场冲突。
    gap = round(weighted - plain, 1)
    if gap > HIDDEN_CRISIS_GAP * 100:
        rel = f"加权高于声量 +{gap}pp，高赞大 V 主导的隐性危机"
    elif gap > 0:
        rel = f"加权略高于声量 +{gap}pp（未达 {HIDDEN_CRISIS_GAP * 100:.0f}pp 隐性危机判据）"
    elif gap < 0:
        rel = f"加权低于声量 {gap}pp，负面集中在低影响力讨论"
    else:
        rel = "声量与加权完全一致"

    def _clip(t, width):
        """截断必须显式标注。_clip_label 落在句读上时不加省略号，这里统一补，
        让读者知道还有下文——完整原文本就随 quote 附带，不补写任何原文没有的字。"""
        t = (t or "").strip()
        c = _clip_label(t, width)
        return c if c == t else c.rstrip("…") + "…"

    root_causes = [{"cause": _clip(m.risk_reason or m.title, 120), "quote": m.content, "mention_id": m.id}
                   for m in top_neg[:3]]
    comp = space["competitors"]
    matrix = [{"point": (m.topics[0] if m.topics else "口碑"), "us": _clip(m.risk_reason or m.title, 80),
               "them": f"{comp[i % len(comp)]} 在同议题下的对照口径"}
              for i, m in enumerate(top_neg[:3])] if comp else []
    lead = top_neg[0] if top_neg else None
    ev_clause = f"确认问题集中在 {ev_txt}。" if hot_events else ""
    draft = (f"关于近期知乎上集中讨论的{space['brand']}相关问题，我们已逐条核对用户提供的实测记录与版本信息，"
             f"{ev_clause}本周内公布复现条件与修复时间表，并开放专项售后通道；"
             f"进展将在官方账号逐条同步，不做无凭据承诺，也不把产品缺陷归因于用户操作。")
    return {
        "demo": demo,
        "source": "template",       # 正文是模板草稿，不是大模型输出；三个渲染点必须据此标注
        "overview": (f"[{src}] {space['name']}：共 {n} 条知乎讨论，声量负面占比 {plain}%，"
                     f"影响力加权负面占比 {weighted}%（{rel}）。{ev_sent}"),
        "root_causes": root_causes,
        "grounding_rate": 1.0 if root_causes else None,
        "competitor_matrix": matrix,
        "pr_actions": [{"scene": f"{space['brand']} 高赞负面集中回应", "draft": draft}] if lead else [],
        "stats": {"total": n, "negative_ratio": round(plain / 100, 3), "weighted_negative_ratio": round(weighted / 100, 3)},
    }


_SPIKE_RE = re.compile(
    r"^(\[声量爆发·[^\]]+\] )(.+?)：(\d+) 条负面中最高赞同 (.+?)"
    r"（接口未提供事件标识，本条未做事件聚类）$")


def backfill_spike_caliber(db: Session) -> int:
    """把**存量库**里旧口径的声量爆发告警改写成新口径，返回改写条数。

    【为什么必须回填】seed_space 只在首次播种时跑；同一 sandbox / 固定评委账号
    再次登录走的是纯 SELECT 复用路径，永远看不到新文案。只改播种代码等于
    「新沙盒对、我们公布出去的测试账号错」——而那个账号正是评委最可能用的入口。

    【只认自己生成的模板】正则精确匹配 seed_space 的无事件键分支，
    不匹配的一律不动（真 hot_list 命中、有事件键的分支、用户自建告警都不碰）。
    幂等：已带新口径标记的直接跳过。计数一律从该组织**自己的**提及重算，
    不沿用消息里的旧数字，也不删任何告警行（status 等用户操作原样保留）。
    """
    rows = db.execute(select(Alert).where(Alert.kind == "spike")).scalars().all()
    todo = {}
    for a in rows:
        msg = a.message or ""
        if "未计入本品牌口径" in msg or "跨品牌话题合计" in msg:
            continue
        m = _SPIKE_RE.match(msg)
        if m:
            todo.setdefault(a.org_id, []).append((a, m))
    changed = 0
    for oid, pairs in todo.items():
        ms = db.execute(select(Mention).where(Mention.org_id == oid)).scalars().all()
        neg_all = [x for x in ms if x.sentiment == "negative"]
        comp_neg = [x for x in neg_all if x.is_competitor]
        top = sorted([x for x in neg_all if not x.is_competitor], key=lambda x: -(x.upvotes or 0))
        mon = db.execute(select(Monitor).where(Monitor.org_id == oid)).scalars().first()
        plaza = bool(mon and mon.brand == "全网热榜")
        comp_txt = f"；另有 {len(comp_neg)} 条竞品负面，未计入本品牌口径" if comp_neg else ""
        for a, m in pairs:
            prefix, subject = m.group(1), m.group(2)
            if plaza:
                subject = "热榜广场（跨品牌话题合计 · 接口未返回品牌归属，无法区分本品/竞品）"
            if top:
                up_txt = top[0].upvotes if top[0].upvotes is not None else "未返回"
                a.message = (f"{prefix}{subject}：{len(top)} 条负面中最高赞同 {up_txt}"
                             f"（接口未提供事件标识，本条未做事件聚类）{comp_txt}")
            else:
                a.message = (f"{prefix}{subject}：本品牌 0 条负面；"
                             f"{len(comp_neg)} 条负面全部来自竞品，未计入本品牌口径"
                             f"（接口未提供事件标识，本条未做事件聚类）")
            changed += 1
    if changed:
        db.commit()
    return changed


def mark_truncated(s: str) -> str:
    """随包语料里有些 risk_reason 在**分析检查点里就已断尾**（例：「…遥控器设计（称」）。

    装载 / 拼接 / 渲染全链路都没有切片——断的是数据本身。铁律是不补写内容，
    那就只能显式标注截断，否则界面上是一句读不通的半话，读者以为产品渲染坏了。
    判据保守：只认**可证**的结构不完整（成对符号缺右半边），不靠「末尾没句号」猜，
    避免把本来就完整的短句误标成截断。
    """
    s = s or ""
    if not s:
        return s
    for left, right in (("（", "）"), ("(", ")"), ("「", "」"), ("《", "》"), ("【", "】")):
        if s.count(left) > s.count(right):
            return s + "……（语料在此截断，完整表述见原帖）"
    return s


def existing_space_monitor(db: Session, org: Organization, space: dict):
    return db.execute(select(Monitor).where(Monitor.org_id == org.id, Monitor.brand == space["brand"])).scalars().first()


# ---------------- V12 懒加载：评委首访某空间时才把该空间语料落库 ----------------
def space_key_of_slug(slug: str) -> str:
    """从沙盒 slug 反解产业空间 key；非沙盒 slug 返回 ""。

    只在调用方已用 services._sandbox_slug_re().fullmatch 精确验明身份后才调用，
    所以这里可以安心按 demo-login 的生成规则拆串：judge-<key>-<tag> 去掉前缀后
    rsplit('-', 1)[0] 即 key（hot_plaza 只含下划线不含连字符，不会被误切）；
    兼容旧单组织沙盒 dji-judge / dji-judge-<tag>。
    """
    s = slug or ""
    if s.startswith("judge-"):
        return s[len("judge-"):].rsplit("-", 1)[0]
    if s.startswith("dji-judge"):
        return "dji"
    return ""


def checkpoint_wal(db: Session) -> None:
    """尽力把 WAL 合回主库并截断（busy 就忽略）。

    为什么必须做：WAL 模式下一次灌数会留下与主库同量级的 -wal 文件，
    实测 demo-login 后 61.17 MB 增量里有 30.91 MB 是没人复位的 WAL。
    走独立 AUTOCOMMIT 连接而不是当前会话：会话里执行 PRAGMA 会开一个新事务，
    自己的读事务就会让 TRUNCATE 拿不到独占权，永远 busy。
    """
    try:
        from .database import engine
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    except SQLAlchemyError:      # 别的连接正在读写 → 本次跳过，下次请求再试
        pass


def ensure_demo_space_seeded(db: Session, org: Organization) -> bool:
    """按需灌数：返回 True 表示本次真的落库了该空间的演示语料。

    挂在 auth.current_org 末尾，一处覆盖全部 HTTP 数据路径。设计要点（每条都对应实测坑）：
    - **slug 精确闸门**：真实客户组织（含 slug 恰好叫 judge-capital-xxxx 的）立即返回，
      零 SELECT 之外的开销、零写入；
    - **幂等判据 = Monitor 存在性**：Mention 的唯一约束是 (monitor_id, external_id)，
      而 seed_space 每次新建 Monitor，裸调第二次不会撞约束，会静默灌成
      2 监控 / 600 条 / 2 份简报（已实证）。所以只能靠「该品牌监控是否已存在」判幂等；
    - **锁内双检**：等锁期间别的请求可能刚灌完，不重查就重复插；
    - **话题独立判据 count==0**：本函数抢锁超时跳过后，GET /hot-topics 会自己灌 100 条，
      下次再进来若沿用「监控不存在」这一条判据就会再灌 100 → 200 条；
    - **不以 zhihu_api.configured() 为闸门**：配了官方 Key 的演示沙盒同样要能逛离线智库；
    - **finally 必须释放锁**：_org_lock 是不可重入 threading.Lock，持锁返回会让端点体
      再取同一把锁时自死锁；
    - **绝不让 GET 500**：任何异常都 rollback + 记日志后返回 False，下次请求自动重试。
    """
    from . import services                      # 局部 import：services 反向依赖本模块，避免环
    slug = org.slug or ""
    if not services._sandbox_slug_re().fullmatch(slug):
        return False
    space = SPACE_BY_KEY.get(space_key_of_slug(slug))
    if space is None:
        return False
    if existing_space_monitor(db, org, space) is not None:   # 幂等快路径：纯 SELECT
        return False
    lock = services._org_lock(org.id)
    if not lock.acquire(timeout=2):             # 该组织正在深采/灌数 → 本次跳过，不挂死请求线程
        return False
    try:
        if existing_space_monitor(db, org, space) is not None:   # 锁内双检
            return False
        seed_space(db, org, space)
        if (db.execute(select(func.count(HotTopic.id)).where(HotTopic.org_id == org.id)).scalar() or 0) == 0:
            seed_hot_topics(db, org)
        db.commit()
        checkpoint_wal(db)
        return True
    except Exception:      # 主要是 SQLAlchemyError（唯一约束/锁超时）；兜住任何异常，GET 绝不因此 500
        db.rollback()
        _log.warning("演示空间 %s 懒加载失败（org=%s），本次按现状返回，下次请求重试", space["key"], org.id, exc_info=True)
        return False
    finally:
        lock.release()